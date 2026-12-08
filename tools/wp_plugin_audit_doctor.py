"""WordPress plugin inventory audit CLI.

Reads a WordPress plugin inventory CSV export (one row per
plugin: plugin id, name, slug, version, latest version,
active flag, last updated date, active installs, tested up
to version, PHP version required, author) and audits it
for the plugin rot that quietly puts a site at risk:
plugins not updated in a long time, plugins with no release
in two or more years, inactive plugins still installed,
plugins whose tested-up-to version lags the current
WordPress release, plugins that need a newer PHP than the
site runs, plugins with an update available, plugins with
very low install counts, duplicate plugin slugs, and bad
data such as malformed rows, invalid dates, and invalid
versions or install counts, plus a risk-ranked plugin
table.

Plugins are where WordPress sites get hurt. Patchstack
counted 11,334 new WordPress ecosystem vulnerabilities in
2025, up 42 percent on 2024, and 91 percent of new
vulnerabilities were in plugins. 46 percent had no fix at
disclosure, and 155 plugins with 10,000 or more installs
had no release in two or more years, covering more than
4,010,000 installs. Wordfence, Patchstack, and WPScan scan
live inside WordPress or paid dashboards, so this tool
audits the plugin inventory export offline, before a site
review, and ranks which plugin to replace or remove first.

Each problem is a finding with a plugin id, a rule name, a
severity (error or warning), and a message. Errors are
abandonment, duplicates, or badly recorded data; warnings
are patterns worth investigating. --check exits 1 when any
error is found, and --strict also fails on warnings.

Dates are parsed defensively. A bad date is reported as a
finding and the row is still audited on the fields that did
parse, so one bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 wp_plugin_audit_doctor.py examples/plugins.csv
    python3 wp_plugin_audit_doctor.py plugins.csv --json --check
    python3 wp_plugin_audit_doctor.py plugins.csv --as-of 2026-11-18
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_STALE_DAYS = 365
DEFAULT_ABANDONED_DAYS = 730
DEFAULT_MIN_INSTALLS = 1000
DEFAULT_CURRENT_WP = "6.9"
DEFAULT_MAX_WP_LAG = 2
DEFAULT_CURRENT_PHP = "8.2"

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

FALSE_VALUES = ("no", "n", "false", "0", "off", "none", "inactive", "")
TRUE_VALUES = ("yes", "y", "true", "1", "on", "active")


class Finding:
    """One audit finding for one plugin."""

    def __init__(self, plugin, rule, severity, message):
        self.plugin = plugin
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"plugin": self.plugin, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.plugin, self.message)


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


def parse_int(text):
    """Parse a whole number field, returning (value, is_valid).

    An empty field means no number was recorded, which is a
    valid state for active installs. A value that is not a
    whole number, or a negative number, is invalid.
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


def parse_version(text):
    """Parse a dotted version string into a tuple of ints.

    Accepts forms like "6.0.9", "1.2", and "8.2", plus a
    trailing pre-release or build suffix such as "-beta" or
    "+build", which is ignored. Returns None for an empty
    string or a value whose dotted parts are not all whole
    numbers, so callers can report it instead of crashing.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    for marker in ("-", "+"):
        if marker in text:
            text = text.split(marker, 1)[0]
    parts = text.split(".")
    numbers = []
    for part in parts:
        part = part.strip()
        if not part or not part.isdigit():
            return None
        numbers.append(int(part))
    if not numbers:
        return None
    return tuple(numbers)


def compare_versions(left, right):
    """Compare two parsed version tuples.

    Returns -1, 0, or 1. A shorter version is padded with
    zeros, so 6.9 and 6.9.0 compare equal.
    """
    width = max(len(left), len(right))
    padded_left = left + (0,) * (width - len(left))
    padded_right = right + (0,) * (width - len(right))
    if padded_left < padded_right:
        return -1
    if padded_left > padded_right:
        return 1
    return 0


def wp_version_lag(tested, current):
    """Return how many minor releases tested lags current.

    WordPress versions are major.minor, so the lag is the
    difference in minor releases, counting a major bump as
    ten minor releases. A negative lag means the plugin was
    tested up to a newer WordPress than the current one.
    """
    tested_major = tested[0]
    tested_minor = tested[1] if len(tested) > 1 else 0
    current_major = current[0]
    current_minor = current[1] if len(current) > 1 else 0
    return ((current_major - tested_major) * 10
            + (current_minor - tested_minor))


def parse_flag(text):
    """Parse a yes/no flag field into True, False, or None.

    An empty field, or one of the no values, means False. A
    yes value means True. Any other non-empty value is not
    a recognised flag, so None is returned and the caller
    reports it.
    """
    if text is None:
        return None
    text = text.strip()
    if text.lower() in FALSE_VALUES:
        return False
    if text.lower() in TRUE_VALUES:
        return True
    return None


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def fmt_days(days):
    """Format a day count with one decimal place."""
    return "%.1f" % days


def days_between(earlier, later):
    """Return the days from earlier to later as a float."""
    return (later - earlier).total_seconds() / 86400.0


def normalize_slug(slug):
    """Normalize a slug for duplicate detection."""
    return slug.strip().casefold()


def truncate(text, width):
    """Shorten text to width characters, with an ellipsis."""
    if len(text) <= width:
        return text
    return text[:width - 3] + "..."


def parse_csv(path, as_of):
    """Parse a WordPress plugin inventory CSV export.

    Returns (plugins, findings). Each plugin is a dict with
    the id, name, slug, parsed version and latest version,
    active flag, parsed last updated date, active installs,
    parsed tested up to version, parsed required PHP version,
    and author. Rows with the wrong number of fields are
    reported as malformed-row errors and skipped, never a
    crash. A UTF-8 BOM header is handled. Extra columns are
    ignored.
    """
    findings = []
    plugins = []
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
        id_column = find_column(header, ("plugin_id", "plugin", "id"))
        if id_column is None:
            raise ValueError(
                "%s has no plugin_id column (header is: %s)"
                % (path, ", ".join(header)))
        name_column = find_column(header, ("name", "plugin_name"))
        slug_column = find_column(header, ("slug", "plugin_slug"))
        version_column = find_column(header, ("version",))
        latest_column = find_column(
            header, ("latest_version", "latest", "newest_version"))
        active_column = find_column(
            header, ("active", "active_flag", "is_active"))
        updated_column = find_column(
            header, ("last_updated", "updated", "last_update",
                     "last_updated_date", "update_date"))
        installs_column = find_column(
            header, ("active_installs", "installs",
                     "active_installations"))
        tested_column = find_column(
            header, ("tested_up_to", "tested",
                     "tested_up_to_version", "tested_upto"))
        php_column = find_column(
            header, ("requires_php", "php", "php_version",
                     "requires_php_version"))
        author_column = find_column(header, ("author",))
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
            plugin_id = cells[id_column] or "row %d" % line_number
            plugin = {"id": plugin_id,
                      "name": (cells[name_column]
                               if name_column else ""),
                      "slug": (cells[slug_column]
                               if slug_column else ""),
                      "version": None,
                      "latest_version": None,
                      "active": None,
                      "last_updated": None,
                      "active_installs": None,
                      "tested_up_to": None,
                      "requires_php": None,
                      "author": (cells[author_column]
                                 if author_column else ""),
                      "version_invalid": False,
                      "latest_invalid": False,
                      "installs_invalid": False,
                      "tested_invalid": False,
                      "php_invalid": False,
                      "updated_invalid": False,
                      "active_unknown": False,
                      "line": line_number}
            for column, key, invalid_key, label in (
                    (version_column, "version", "version_invalid",
                     "version"),
                    (latest_column, "latest_version",
                     "latest_invalid", "latest_version")):
                if column is None:
                    continue
                raw = cells[column]
                if not raw:
                    continue
                parsed = parse_version(raw)
                if parsed is None:
                    plugin[invalid_key] = True
                    findings.append(Finding(
                        plugin_id, "invalid-version", "error",
                        "%s %r is not a readable version, so "
                        "the update check was skipped for this "
                        "plugin" % (label, raw)))
                else:
                    plugin[key] = parsed
            if active_column is not None:
                raw = cells[active_column]
                if raw:
                    parsed = parse_flag(raw)
                    if parsed is None:
                        plugin["active_unknown"] = True
                        findings.append(Finding(
                            plugin_id, "unknown-active-flag",
                            "warning",
                            "active flag %r is not a recognised "
                            "yes or no value, so the plugin was "
                            "treated as active" % raw))
                    else:
                        plugin["active"] = parsed
                else:
                    plugin["active"] = False
            if updated_column is not None:
                raw = cells[updated_column]
                if raw:
                    parsed = parse_date(raw)
                    if parsed is None:
                        plugin["updated_invalid"] = True
                        findings.append(Finding(
                            plugin_id, "invalid-date", "error",
                            "last_updated %r is not a readable "
                            "date" % raw))
                    else:
                        plugin["last_updated"] = parsed
            if installs_column is not None:
                installs, valid = parse_int(cells[installs_column])
                if not valid:
                    plugin["installs_invalid"] = True
                    findings.append(Finding(
                        plugin_id, "invalid-installs", "error",
                        "active_installs %r is not a valid "
                        "non-negative whole number, so it was "
                        "left out of the installs total"
                        % cells[installs_column]))
                else:
                    plugin["active_installs"] = installs
            if tested_column is not None:
                raw = cells[tested_column]
                if raw:
                    parsed = parse_version(raw)
                    if parsed is None:
                        plugin["tested_invalid"] = True
                        findings.append(Finding(
                            plugin_id, "invalid-tested-up-to",
                            "error",
                            "tested_up_to %r is not a readable "
                            "version, so the WordPress lag check "
                            "was skipped for this plugin" % raw))
                    else:
                        plugin["tested_up_to"] = parsed
            if php_column is not None:
                raw = cells[php_column]
                if raw:
                    parsed = parse_version(raw)
                    if parsed is None:
                        plugin["php_invalid"] = True
                        findings.append(Finding(
                            plugin_id, "invalid-php-required",
                            "error",
                            "requires_php %r is not a readable "
                            "version, so the PHP check was "
                            "skipped for this plugin" % raw))
                    else:
                        plugin["requires_php"] = parsed
            plugins.append(plugin)
    return plugins, findings


def audit(plugins, as_of, stale_days=DEFAULT_STALE_DAYS,
          abandoned_days=DEFAULT_ABANDONED_DAYS,
          min_installs=DEFAULT_MIN_INSTALLS,
          current_wp=DEFAULT_CURRENT_WP,
          max_wp_lag=DEFAULT_MAX_WP_LAG,
          current_php=DEFAULT_CURRENT_PHP):
    """Audit a parsed plugin list and return a list of findings."""
    findings = []
    current_wp_parsed = parse_version(current_wp)
    current_php_parsed = parse_version(current_php)
    for plugin in plugins:
        plugin_id = plugin["id"]
        if not plugin["name"]:
            findings.append(Finding(
                plugin_id, "missing-name", "error",
                "plugin has no name, so it cannot be found by "
                "its name or checked by name"))
        if not plugin["slug"]:
            findings.append(Finding(
                plugin_id, "missing-slug", "warning",
                "plugin has no slug, so it cannot be checked "
                "for duplicate slugs or matched to the plugin "
                "directory"))
        if plugin["version"] is None \
                and not plugin["version_invalid"]:
            findings.append(Finding(
                plugin_id, "missing-version", "warning",
                "plugin has no version recorded, so the update "
                "check was skipped for this plugin"))
        if plugin["last_updated"] is None:
            if not plugin["updated_invalid"]:
                findings.append(Finding(
                    plugin_id, "missing-last-updated", "warning",
                    "plugin has no last updated date recorded, "
                    "so the stale and abandoned checks were "
                    "skipped for this plugin"))
        else:
            age = days_between(plugin["last_updated"], as_of)
            if age > abandoned_days:
                findings.append(Finding(
                    plugin_id, "abandoned-plugin", "error",
                    "last updated %s, %s days ago, more than "
                    "the %d day abandoned threshold, so the "
                    "plugin has had no release in over two "
                    "years"
                    % (plugin["last_updated"].strftime("%Y-%m-%d"),
                       fmt_days(age), abandoned_days)))
            elif age > stale_days:
                findings.append(Finding(
                    plugin_id, "stale-plugin", "error",
                    "last updated %s, %s days ago, more than "
                    "the %d day stale threshold, so the plugin "
                    "is due a review"
                    % (plugin["last_updated"].strftime("%Y-%m-%d"),
                       fmt_days(age), stale_days)))
        if plugin["active"] is False:
            findings.append(Finding(
                plugin_id, "inactive-installed", "warning",
                "plugin is inactive but still installed, so "
                "it should be removed if it is no longer "
                "needed"))
        if plugin["version"] is not None \
                and plugin["latest_version"] is not None:
            if compare_versions(plugin["latest_version"],
                                plugin["version"]) > 0:
                findings.append(Finding(
                    plugin_id, "update-available", "warning",
                    "version %s is installed but version %s "
                    "is available, so the plugin is behind on "
                    "updates"
                    % (".".join(str(part)
                                for part in plugin["version"]),
                       ".".join(str(part)
                                for part in
                                plugin["latest_version"]))))
        if plugin["active_installs"] is not None \
                and plugin["active_installs"] < min_installs:
            findings.append(Finding(
                plugin_id, "low-installs", "warning",
                "plugin has only %s active installs, below "
                "the minimum of %s, so very few sites use it "
                "and it is more likely to be abandoned"
                % (format(plugin["active_installs"], ",d"),
                   format(min_installs, ",d"))))
        if plugin["tested_up_to"] is not None \
                and current_wp_parsed is not None:
            lag = wp_version_lag(plugin["tested_up_to"],
                                 current_wp_parsed)
            if lag > 0:
                if lag > max_wp_lag:
                    severity = "error"
                    note = "more than the %d release lag limit" \
                        % max_wp_lag
                else:
                    severity = "warning"
                    note = "within the %d release lag limit" \
                        % max_wp_lag
                findings.append(Finding(
                    plugin_id, "outdated-tested-up-to", severity,
                    "plugin is tested only up to WordPress %s, "
                    "%d minor %s behind the current "
                    "version %s, %s"
                    % (".".join(str(part) for part in
                                plugin["tested_up_to"]),
                       lag, "release" if lag == 1 else "releases",
                       current_wp, note)))
        if plugin["requires_php"] is not None \
                and current_php_parsed is not None:
            if compare_versions(plugin["requires_php"],
                                current_php_parsed) > 0:
                findings.append(Finding(
                    plugin_id, "php-version-mismatch", "error",
                    "plugin requires PHP %s but the site runs "
                    "PHP %s, so the plugin will not run"
                    % (".".join(str(part) for part in
                                plugin["requires_php"]),
                       current_php)))
    findings.extend(check_duplicate_slugs(plugins))
    return findings


def check_duplicate_slugs(plugins):
    """Flag duplicate plugin slugs.

    Slugs are compared case-insensitively. Each duplicate is
    reported once, on the later row, so the report reads in
    export order.
    """
    findings = []
    seen = {}
    for plugin in plugins:
        slug = plugin["slug"]
        if not slug:
            continue
        normalized = normalize_slug(slug)
        if normalized in seen:
            findings.append(Finding(
                plugin["id"], "duplicate-slug", "error",
                "slug %r is already used by plugin %s, so the "
                "two rows describe the same plugin or one of "
                "them is a copy" % (slug, seen[normalized])))
        else:
            seen[normalized] = plugin["id"]
    return findings


def risk_score(errors, warnings):
    """Return the risk score for a plugin's finding counts."""
    return errors * 10 + warnings * 3


def risk_level(score):
    """Return the risk level label for a risk score."""
    if score >= 20:
        return "HIGH"
    if score >= 6:
        return "MEDIUM"
    return "LOW"


def risk_table(plugins, findings, as_of):
    """Return the risk-ranked plugin rows.

    Plugins with at least one finding and a parseable last
    updated date are ranked by risk score, then by active
    installs, both highest first, then by slug: the riskiest
    widely installed plugin is the one to deal with first.
    """
    counts = {}
    for item in findings:
        counts.setdefault(item.plugin, [0, 0])
        if item.severity == "error":
            counts[item.plugin][0] += 1
        else:
            counts[item.plugin][1] += 1
    rows = []
    for plugin in plugins:
        if plugin["id"] not in counts:
            continue
        errors, warnings = counts[plugin["id"]]
        score = risk_score(errors, warnings)
        rows.append({
            "plugin": plugin["id"],
            "name": plugin["name"],
            "slug": plugin["slug"],
            "risk": risk_level(score),
            "score": score,
            "findings": errors + warnings,
            "installs": plugin["active_installs"]
                        if plugin["active_installs"] is not None
                        else 0,
            "last_updated": plugin["last_updated"]})
    rows.sort(key=lambda item: (-item["score"],
                                -item["installs"],
                                item["slug"]))
    return rows


def summarize(plugins, findings, as_of):
    """Return the summary counts for a plugin list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    total_installs = sum(
        plugin["active_installs"] for plugin in plugins
        if plugin["active_installs"] is not None)
    return {"plugins": len(plugins),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "active": sum(
                1 for plugin in plugins
                if plugin["active"] is not False),
            "inactive": sum(
                1 for plugin in plugins
                if plugin["active"] is False),
            "stale_plugins": sum(
                1 for item in findings
                if item.rule == "stale-plugin"),
            "abandoned_plugins": sum(
                1 for item in findings
                if item.rule == "abandoned-plugin"),
            "updates_available": sum(
                1 for item in findings
                if item.rule == "update-available"),
            "duplicate_slugs": sum(
                1 for item in findings
                if item.rule == "duplicate-slug"),
            "total_installs": total_installs,
            "risk_table": risk_table(plugins, findings, as_of)}


def render_text(plugins, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Plugins: %(plugins)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Active: %(active)d, inactive: %(inactive)d, "
                 "stale plugins: %(stale_plugins)d, abandoned "
                 "plugins: %(abandoned_plugins)d, updates "
                 "available: %(updates_available)d, duplicate "
                 "slugs: %(duplicate_slugs)d" % summary)
    lines.append("Total active installs: %(total_installs)s"
                 % {"total_installs":
                    format(summary["total_installs"], ",d")})
    lines.append("")
    lines.append("Risk table:")
    lines.append("%-8s %-28s %-6s %5s %8s %12s %12s"
                 % ("plugin", "name", "risk", "score",
                    "findings", "installs", "last updated"))
    for row in summary["risk_table"]:
        lines.append("%-8s %-28s %-6s %5d %8d %12s %12s"
                     % (row["plugin"],
                        truncate(row["name"], 28),
                        row["risk"],
                        row["score"],
                        row["findings"],
                        format(row["installs"], ",d"),
                        row["last_updated"].strftime("%Y-%m-%d")
                        if row["last_updated"] is not None
                        else "-"))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All plugins clean.")
    return "\n".join(lines) + "\n"


def render_json(plugins, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    table = []
    for row in summary["risk_table"]:
        table.append({
            "plugin": row["plugin"],
            "name": row["name"],
            "slug": row["slug"],
            "risk": row["risk"],
            "score": row["score"],
            "findings": row["findings"],
            "installs": row["installs"],
            "last_updated": row["last_updated"].strftime("%Y-%m-%d")
                           if row["last_updated"] is not None
                           else None})
    report["risk_table"] = table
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
        prog="wp-plugin-audit-doctor",
        description="Audit a WordPress plugin inventory CSV "
                    "export for stale and abandoned plugins, "
                    "inactive plugins still installed, plugins "
                    "tested only up to an old WordPress version, "
                    "plugins needing a newer PHP, available "
                    "updates, low install counts, duplicate "
                    "slugs, and bad data.")
    parser.add_argument("csv_file",
                        help="WordPress plugin inventory CSV to audit")
    parser.add_argument("--stale-days", type=parse_int_arg,
                        default=DEFAULT_STALE_DAYS,
                        help="a plugin not updated in more than "
                        "this many days is flagged as stale "
                        "(default: 365)")
    parser.add_argument("--abandoned-days", type=parse_int_arg,
                        default=DEFAULT_ABANDONED_DAYS,
                        help="a plugin not updated in more than "
                        "this many days is flagged as abandoned "
                        "(default: 730)")
    parser.add_argument("--min-installs", type=parse_int_arg,
                        default=DEFAULT_MIN_INSTALLS,
                        help="a plugin with fewer active installs "
                        "than this is flagged as low installs "
                        "(default: 1000)")
    parser.add_argument("--current-wp", default=DEFAULT_CURRENT_WP,
                        help="current WordPress version, for the "
                        "tested-up-to lag check (default: 6.9)")
    parser.add_argument("--max-wp-lag", type=parse_int_arg,
                        default=DEFAULT_MAX_WP_LAG,
                        help="a plugin tested up to more than "
                        "this many minor WordPress releases "
                        "behind the current version is an error "
                        "instead of a warning (default: 2)")
    parser.add_argument("--current-php", default=DEFAULT_CURRENT_PHP,
                        help="PHP version the site runs, for the "
                        "required PHP check (default: 8.2)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last updated dates "
                        "against, for example 2026-11-18 "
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
    if parse_version(args.current_wp) is None:
        print("error: --current-wp %r is not a readable version"
              % args.current_wp, file=sys.stderr)
        return 2
    if parse_version(args.current_php) is None:
        print("error: --current-php %r is not a readable version"
              % args.current_php, file=sys.stderr)
        return 2
    try:
        plugins, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(plugins, as_of,
                          stale_days=args.stale_days,
                          abandoned_days=args.abandoned_days,
                          min_installs=args.min_installs,
                          current_wp=args.current_wp,
                          max_wp_lag=args.max_wp_lag,
                          current_php=args.current_php))
    summary = summarize(plugins, findings, as_of)
    if args.json:
        report = render_json(plugins, findings, summary)
    else:
        report = render_text(plugins, findings, summary)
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
