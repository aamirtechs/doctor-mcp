"""WordPress theme inventory audit CLI.

Reads a WordPress theme inventory CSV export (one row per
theme: theme name, slug, version, latest version, active
flag, parent slug, last updated date, active installs,
requires WordPress version, tested up to WordPress
version, author, source, customizations flag) and audits
it for the theme hygiene problems that Site Health and
hardening guides flag: inactive themes still installed
on the server, themes not updated in 12 months, themes
with an available update, child themes whose parent
theme is missing, an active theme whose tested up to
version lags the installed WordPress version, no default
fallback theme installed, duplicate theme slugs, themes
requiring a WordPress version newer than the installed
one, and premium or custom themes with no update source
and no update in 12 months, plus bad data such as
malformed rows, invalid versions, and invalid dates,
with a risk-ranked per-theme table and a status summary
counting active, inactive, parent, and fallback themes.

WordPress powers about 39 percent of all websites, and
Patchstack counted 11,334 new ecosystem vulnerabilities
in 2025, 9 percent of them in themes, 46 percent with no
fix at disclosure. WordPress Site Health itself flags
inactive themes with "You should remove inactive
themes", and hardening guides say to delete unused
themes while keeping the active theme, its parent, and
one current default theme as a fallback, because
inactive theme PHP still sits on the server and can be
called directly by an attacker. This tool audits the
theme inventory offline, before anything is deleted,
and ranks which themes are the risk.

Each problem is a finding with a theme slug, a rule
name, a severity (error or warning), and a message.
Errors are missing parents, missing fallbacks,
duplicates, incompatible requirements, inactive
themes beyond the allowance, or badly recorded data;
warnings are staleness, available updates, and lagging
tested up to versions. --check exits 1 when any error
is found, and --strict also fails on warnings.

Judgment calls, all documented here and in the README
and CHANGELOG:

* The inactive check exempts the active theme, its
  parent, and one default Twenty theme, the fallback.
  The fallback is the newest inactive Twenty theme by
  last updated date, ties broken by slug, because the
  most recently updated default theme is the current
  one. Beyond those exempt themes, the first
  --allow-inactive inactive themes (default 1), again
  the most recently updated, are allowed, and each
  further inactive theme is an error. The allowance
  exists so a site can keep one extra inactive theme,
  for example one under evaluation, without failing.
  An inactive theme with customizations recorded gets
  a note in its message to export the customizations
  before deleting.
* A fallback theme is any theme whose slug starts with
  "twenty", case-insensitively. If the active theme is
  itself a Twenty theme, a default theme is installed,
  so the no-fallback check passes, and an inactive
  Twenty theme is still exempted as the fallback
  candidate.
* Staleness is measured in calendar months, not days:
  a theme is stale when its last updated date is
  before the audit date minus --stale-months months,
  with the day clamped to the end of the month when
  the target month is shorter. A theme updated exactly
  --stale-months ago passes. Dates are compared as
  datetimes, so a date-only value means midnight UTC
  at the start of that day.
* A premium or custom theme that is stale gets the
  premium-no-update-source warning instead of the
  generic stale-theme warning, because the specific
  rule (no wordpress.org update channel and no update
  in the window) replaces the generic one. It needs a
  last updated date to run; without one, neither rule
  fires. A premium or custom theme updated within the
  window is clean.
* Version comparison splits on dots, strips a leading
  "v", and compares the leading digits of each
  segment numerically, padding the shorter side with
  zeros, so 1.0 equals 1.0.0 and 1.10 is newer than
  1.9. A version with no leading digits at all, such
  as "banana", is invalid. A blank version is an
  invalid-version error, and the update check is
  skipped for that theme. A blank latest version
  means no update is known, so the update check is
  skipped silently, which is the normal case for
  premium and custom themes with no update feed. A
  theme whose version is ahead of its latest version
  is not flagged.
* The tested up to check applies to the active theme
  only, since only the theme in use has to run on the
  installed WordPress version. Tested up to equal to
  --wp-version passes. A blank tested up to value
  means the check cannot run, so it is skipped.
* A theme requiring a WordPress version newer than
  --wp-version is an error. A requirement equal to
  --wp-version passes. A blank requirement means the
  check cannot run, so it is skipped.
* A blank source is treated as wordpress.org, the
  common case for an export that omits the column.
  "wordpress", "wp.org", and "wordpress.org" all
  count as wordpress.org. Any other non-blank source
  is an invalid-source error, and the theme is then
  treated as wordpress.org for the stale and premium
  checks.
* A child theme is any theme with a non-empty parent
  slug. Its parent passes when a theme with that slug
  is installed, whatever its status. A missing parent
  is an error.
* Duplicate slugs are compared case-insensitively
  with surrounding whitespace stripped. Each
  duplicate is reported once, on the later row. The
  risk table groups by slug, so duplicate rows share
  one table row with their findings combined.
* The audit does not flag an inventory with no active
  theme. WordPress always has one, and the checks
  that need the active theme simply do not run.
* An invalid active flag is an error, and the theme
  is treated as not active. An invalid installs value
  is an error, and the installs count is unknown. An
  invalid customizations flag is an error, and the
  theme is treated as having no customizations.
* Rows with a bad version, date, flag, or installs
  value are reported as findings and still audited on
  the fields that did parse, so one bad row never
  crashes the run. A row with the wrong number of
  fields, or with no slug, is reported as a
  malformed-row or missing-theme-slug error and
  skipped. A row with a slug but no name is reported
  as a missing-theme-name error and still audited,
  using the slug as its display name. When the name
  column itself is absent from the header, the slug
  is the display name and no missing-name finding is
  raised.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 wp_theme_doctor.py examples/themes.csv
    python3 wp_theme_doctor.py themes.csv --as-of 2026-12-06
    python3 wp_theme_doctor.py themes.csv --json --check
    python3 wp_theme_doctor.py themes.csv --wp-version 7.1
    cat themes.csv | python3 wp_theme_doctor.py
"""

import argparse
import calendar
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_STALE_MONTHS = 12
DEFAULT_WP_VERSION = "7.1"
DEFAULT_ALLOW_INACTIVE = 1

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

WORDPRESS_ORG_SOURCES = ("wordpress.org", "wordpress", "wp.org")
PREMIUM_SOURCES = ("premium", "custom")


class Finding:
    """One audit finding for one theme."""

    def __init__(self, theme, rule, severity, message):
        self.theme = theme
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"theme": self.theme, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.theme, self.message)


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


def parse_version(text):
    """Parse a version string into a tuple of ints, or None.

    Splits on dots, strips a leading "v", and takes the
    leading digits of each segment, so 1.0beta reads as
    (1, 0). Returns None for a blank value or one with no
    leading digits at all, such as "banana".
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    if text[0] in ("v", "V"):
        text = text[1:]
    parts = text.split(".")
    digits = ""
    for char in parts[0]:
        if char.isdigit():
            digits += char
        else:
            break
    if not digits:
        return None
    values = [int(digits)]
    for part in parts[1:]:
        digits = ""
        for char in part:
            if char.isdigit():
                digits += char
            else:
                break
        values.append(int(digits) if digits else 0)
    return tuple(values)


def compare_versions(left, right):
    """Compare two version tuples, returning -1, 0, or 1.

    The shorter tuple is padded with zeros, so 1.0 equals
    1.0.0 and 1.10 is newer than 1.9.
    """
    width = max(len(left), len(right))
    padded_left = left + (0,) * (width - len(left))
    padded_right = right + (0,) * (width - len(right))
    if padded_left < padded_right:
        return -1
    if padded_left > padded_right:
        return 1
    return 0


def parse_flag(text):
    """Parse a yes or no flag, returning (value, is_valid).

    Accepts yes, y, true, 1, and on as True, and no, n,
    false, 0, off, and none as False. An empty field means
    the flag was not recorded, which is treated as False
    and valid, matching how WordPress treats a missing
    flag column. Any other value is invalid.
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


def parse_installs(text):
    """Parse an active installs count, returning (value, valid).

    An empty field means no count was recorded, which is a
    valid state for a theme whose installs were not
    exported. A value that is not a whole number, or a
    negative number, is invalid.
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


def parse_source(text):
    """Parse a theme source, returning (source, is_valid).

    wordpress.org, wordpress, and wp.org all count as
    wordpress.org, and premium and custom are kept as
    written. A blank field is treated as wordpress.org,
    the common case for an export that omits the column.
    Any other value is invalid, and the theme is then
    treated as wordpress.org.
    """
    if text is None:
        return "wordpress.org", True
    text = text.strip().lower()
    if not text or text in WORDPRESS_ORG_SOURCES:
        return "wordpress.org", True
    if text in PREMIUM_SOURCES:
        return text, True
    return "wordpress.org", False


def subtract_months(moment, months):
    """Return the moment minus a number of calendar months.

    The day is clamped to the end of the target month when
    the target month is shorter, so 2026-03-31 minus one
    month is 2026-02-28.
    """
    month = moment.month - months
    year = moment.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    day = min(moment.day,
              calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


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


def truncate(text, width):
    """Shorten text to width characters, with an ellipsis."""
    if len(text) <= width:
        return text
    return text[:width - 3] + "..."


def normalize_slug(slug):
    """Normalize a slug for duplicate detection."""
    return " ".join(slug.strip().casefold().split())


def is_fallback_slug(slug):
    """Return True when the slug is a default Twenty theme."""
    return slug.strip().casefold().startswith("twenty")


def parse_csv(handle, as_of):
    """Parse a WordPress theme inventory CSV export.

    Returns (themes, findings). Each theme is a dict with
    the name, slug, parsed version and latest version,
    active flag, parent slug, parsed last updated date,
    active installs count, parsed requires and tested up
    to versions, author, source, and customizations flag.
    Rows with the wrong number of fields, or with no slug,
    are reported as errors and skipped, never a crash. A
    UTF-8 BOM header is handled. Extra columns are
    ignored. Only the slug column is required; the other
    columns are optional, and the checks that need a
    missing column are skipped.
    """
    findings = []
    themes = []
    reader = csv.reader(handle)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("input is empty, no header row found")
    except csv.Error as exc:
        raise ValueError("input is not a readable CSV file: %s" % exc)
    header = [name.strip().lstrip("\ufeff") for name in header]
    slug_column = find_column(header, ("slug", "theme_slug"))
    if slug_column is None:
        raise ValueError(
            "input has no slug column (header is: %s)"
            % ", ".join(header))
    name_column = find_column(header, ("theme_name", "theme",
                                       "name"))
    version_column = find_column(
        header, ("version", "current_version"))
    latest_column = find_column(
        header, ("latest_version", "latest", "newest_version"))
    active_column = find_column(
        header, ("active", "active_flag", "is_active"))
    parent_column = find_column(
        header, ("parent_slug", "parent", "parent_theme"))
    updated_column = find_column(
        header, ("last_updated", "last_updated_date", "updated",
                 "last_modified", "modified", "updated_date"))
    installs_column = find_column(
        header, ("active_installs", "installs",
                 "active_install_count"))
    requires_column = find_column(
        header, ("requires_wp", "requires_wordpress",
                 "requires_wp_version", "requires"))
    tested_column = find_column(
        header, ("tested_up_to", "tested_up_to_wp", "tested",
                 "tested_up_to_wp_version"))
    author_column = find_column(header, ("author",))
    source_column = find_column(header, ("source", "theme_source"))
    custom_column = find_column(
        header, ("customizations", "customizations_flag",
                 "has_customizations", "customized"))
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
        slug = cells[slug_column]
        if not slug:
            findings.append(Finding(
                "row %d" % line_number, "missing-theme-slug",
                "error",
                "row has no theme slug, so it was skipped"))
            continue
        name = cells[name_column] if name_column else slug
        theme = {"name": name,
                 "slug": slug,
                 "version": None,
                 "latest_version": None,
                 "active": False,
                 "parent_slug": (cells[parent_column]
                                 if parent_column else ""),
                 "last_updated": None,
                 "active_installs": None,
                 "requires_wp": None,
                 "tested_up_to": None,
                 "author": (cells[author_column]
                            if author_column else ""),
                 "source": "wordpress.org",
                 "customizations": False,
                 "version_invalid": False,
                 "latest_invalid": False,
                 "requires_invalid": False,
                 "tested_invalid": False,
                 "line": line_number}
        if name_column is not None and not name:
            findings.append(Finding(
                slug, "missing-theme-name", "error",
                "theme %s has no theme name recorded, so the "
                "slug is used as its display name" % slug))
        if version_column is not None:
            raw = cells[version_column]
            if not raw:
                theme["version_invalid"] = True
                findings.append(Finding(
                    slug, "invalid-version", "error",
                    "version is blank, so the update check was "
                    "skipped for this theme"))
            else:
                parsed = parse_version(raw)
                if parsed is None:
                    theme["version_invalid"] = True
                    findings.append(Finding(
                        slug, "invalid-version", "error",
                        "version %r is not a readable version "
                        "number, so the update check was skipped "
                        "for this theme" % raw))
                else:
                    theme["version"] = parsed
        if latest_column is not None:
            raw = cells[latest_column]
            if raw:
                parsed = parse_version(raw)
                if parsed is None:
                    theme["latest_invalid"] = True
                    findings.append(Finding(
                        slug, "invalid-version", "error",
                        "latest version %r is not a readable "
                        "version number, so the update check was "
                        "skipped for this theme" % raw))
                else:
                    theme["latest_version"] = parsed
        if active_column is not None:
            active, valid = parse_flag(cells[active_column])
            if not valid:
                findings.append(Finding(
                    slug, "invalid-active", "error",
                    "active %r is not a readable yes or no "
                    "value, so the theme was treated as not "
                    "active" % cells[active_column]))
            else:
                theme["active"] = active
        if updated_column is not None:
            raw = cells[updated_column]
            if raw:
                parsed = parse_date(raw)
                if parsed is None:
                    findings.append(Finding(
                        slug, "invalid-date", "error",
                        "last_updated %r is not a readable date"
                        % raw))
                else:
                    theme["last_updated"] = parsed
        if installs_column is not None:
            installs, valid = parse_installs(
                cells[installs_column])
            if not valid:
                findings.append(Finding(
                    slug, "invalid-installs", "error",
                    "active_installs %r is not a valid "
                    "non-negative whole number, so the installs "
                    "count is unknown for this theme"
                    % cells[installs_column]))
            else:
                theme["active_installs"] = installs
        for column, key, label in (
                (requires_column, "requires_wp", "requires_wp"),
                (tested_column, "tested_up_to", "tested_up_to")):
            if column is None:
                continue
            raw = cells[column]
            if not raw:
                continue
            parsed = parse_version(raw)
            if parsed is None:
                theme[key + "_invalid"] = True
                findings.append(Finding(
                    slug, "invalid-version", "error",
                    "%s %r is not a readable version number, "
                    "so that check was skipped for this theme"
                    % (label, raw)))
            else:
                theme[key] = parsed
        if source_column is not None:
            source, valid = parse_source(cells[source_column])
            if not valid:
                findings.append(Finding(
                    slug, "invalid-source", "error",
                    "source %r is not wordpress.org, premium, "
                    "or custom, so the theme was treated as "
                    "wordpress.org" % cells[source_column]))
            theme["source"] = source
        if custom_column is not None:
            custom, valid = parse_flag(cells[custom_column])
            if not valid:
                findings.append(Finding(
                    slug, "invalid-customizations", "error",
                    "customizations %r is not a readable yes "
                    "or no value, so the theme was treated as "
                    "having no customizations"
                    % cells[custom_column]))
            else:
                theme["customizations"] = custom
        themes.append(theme)
    return themes, findings


def check_duplicates(themes):
    """Flag duplicate theme slugs ignoring case.

    Slugs are compared case-insensitively with collapsed
    whitespace. Each duplicate is reported once, on the
    later row, so the report reads in export order.
    """
    findings = []
    seen = {}
    for theme in themes:
        normalized = normalize_slug(theme["slug"])
        if normalized in seen:
            findings.append(Finding(
                theme["slug"], "duplicate-slug", "error",
                "theme slug %r is already used by theme %s, "
                "so the two rows are the same theme recorded "
                "twice" % (theme["slug"], seen[normalized])))
        else:
            seen[normalized] = theme["slug"]
    return findings


def exempt_slugs(themes):
    """Return the slugs exempt from the inactive check.

    The active theme, its parent, and one default Twenty
    theme, the fallback. The fallback is the newest
    inactive Twenty theme by last updated date, ties
    broken by slug, because the most recently updated
    default theme is the current one. A Twenty theme
    with no last updated date counts as the oldest.
    """
    exempt = set()
    active_slugs = set()
    for theme in themes:
        if theme["active"]:
            active_slugs.add(theme["slug"])
            exempt.add(theme["slug"])
            if theme["parent_slug"]:
                exempt.add(theme["parent_slug"])
    fallbacks = [theme for theme in themes
                 if is_fallback_slug(theme["slug"])
                 and theme["slug"] not in active_slugs]
    if fallbacks:
        def fallback_key(item):
            updated = item["last_updated"]
            if updated is None:
                return (1, 0.0, item["slug"])
            return (0, -updated.timestamp(), item["slug"])
        fallbacks.sort(key=fallback_key)
        exempt.add(fallbacks[0]["slug"])
    return exempt


def audit(themes, as_of, stale_months=DEFAULT_STALE_MONTHS,
          wp_version=parse_version(DEFAULT_WP_VERSION),
          allow_inactive=DEFAULT_ALLOW_INACTIVE):
    """Audit a parsed theme list and return findings."""
    findings = []
    exempt = exempt_slugs(themes)
    installed_slugs = {normalize_slug(theme["slug"])
                       for theme in themes}
    inactive = [theme for theme in themes
                if not theme["active"]
                and theme["slug"] not in exempt]
    if len(inactive) > allow_inactive:
        def inactive_key(item):
            updated = item["last_updated"]
            if updated is None:
                return (1, 0.0, item["slug"])
            return (0, -updated.timestamp(), item["slug"])
        allowed = sorted(inactive, key=inactive_key)[:allow_inactive]
        allowed_ids = {id(item) for item in allowed}
        for theme in inactive:
            if id(theme) in allowed_ids:
                continue
            message = ("theme %s is installed but not active, "
                       "so it should be removed from the server"
                       % theme["slug"])
            if theme["customizations"]:
                message += ("; it has customizations recorded, "
                            "so export them before deleting")
            findings.append(Finding(theme["slug"],
                                    "inactive-theme", "error",
                                    message))
    stale_cutoff = subtract_months(as_of, stale_months)
    for theme in themes:
        slug = theme["slug"]
        updated = theme["last_updated"]
        if updated is not None and updated < stale_cutoff:
            age = days_between(updated, as_of)
            if theme["source"] in PREMIUM_SOURCES:
                findings.append(Finding(
                    slug, "premium-no-update-source", "warning",
                    "premium or custom theme last updated %s, "
                    "%s days ago, more than %d months ago, and "
                    "it has no wordpress.org update source, so "
                    "no update channel will ever offer a newer "
                    "version"
                    % (updated.strftime("%Y-%m-%d"), fmt_days(age),
                       stale_months)))
            else:
                findings.append(Finding(
                    slug, "stale-theme", "warning",
                    "theme last updated %s, %s days ago, more "
                    "than %d months ago, so it may be "
                    "abandoned"
                    % (updated.strftime("%Y-%m-%d"), fmt_days(age),
                       stale_months)))
        if theme["version"] is not None \
                and theme["latest_version"] is not None \
                and compare_versions(theme["version"],
                                     theme["latest_version"]) < 0:
            findings.append(Finding(
                slug, "update-available", "warning",
                "theme version %s is behind latest version %s, "
                "so an update is available"
                % (".".join(str(part)
                            for part in theme["version"]),
                   ".".join(str(part)
                            for part in theme["latest_version"]))))
        if theme["parent_slug"] and normalize_slug(
                theme["parent_slug"]) not in installed_slugs:
            findings.append(Finding(
                slug, "missing-parent", "error",
                "child theme needs parent theme %s, which is "
                "not installed, so the child theme cannot load"
                % theme["parent_slug"]))
        if theme["active"] and theme["tested_up_to"] is not None \
                and compare_versions(theme["tested_up_to"],
                                     wp_version) < 0:
            findings.append(Finding(
                slug, "tested-up-to-lag", "warning",
                "active theme is tested up to WordPress %s, "
                "behind the installed WordPress %s, so it may "
                "not work correctly on this version"
                % (".".join(str(part)
                            for part in theme["tested_up_to"]),
                   ".".join(str(part)
                            for part in wp_version))))
        if theme["requires_wp"] is not None \
                and compare_versions(theme["requires_wp"],
                                     wp_version) > 0:
            findings.append(Finding(
                slug, "requires-newer-wp", "error",
                "theme requires WordPress %s, newer than the "
                "installed WordPress %s, so it cannot run "
                "correctly"
                % (".".join(str(part)
                            for part in theme["requires_wp"]),
                   ".".join(str(part)
                            for part in wp_version))))
    if not any(is_fallback_slug(theme["slug"])
               for theme in themes):
        findings.append(Finding(
            "inventory", "no-fallback-theme", "error",
            "no default Twenty theme is installed, so there "
            "is no fallback theme if the active theme breaks"))
    findings.extend(check_duplicates(themes))
    return findings


def theme_risk_table(themes, findings):
    """Return the risk-ranked per-theme table rows.

    One row per distinct theme slug, ranked by errors
    largest first, then warnings largest first, then
    slug. Each row carries the theme name, slug, version,
    active flag, last updated date, error and warning
    counts, and a risk label: high when any error is
    present, medium when only warnings are present, and
    clean when there are no findings.
    """
    counts = {}
    for item in findings:
        key = normalize_slug(item.theme)
        errors, warnings = counts.get(key, (0, 0))
        if item.severity == "error":
            errors += 1
        else:
            warnings += 1
        counts[key] = (errors, warnings)
    rows = []
    seen = set()
    for theme in themes:
        normalized = normalize_slug(theme["slug"])
        if normalized in seen:
            continue
        seen.add(normalized)
        errors, warnings = counts.get(normalized, (0, 0))
        if errors > 0:
            risk = "high"
        elif warnings > 0:
            risk = "medium"
        else:
            risk = "clean"
        rows.append({
            "theme": theme["name"] or theme["slug"],
            "slug": theme["slug"],
            "version": theme["version"],
            "active": theme["active"],
            "last_updated": theme["last_updated"],
            "errors": errors,
            "warnings": warnings,
            "findings": errors + warnings,
            "risk": risk})
    rows.sort(key=lambda item: (-item["errors"],
                                -item["warnings"],
                                item["slug"].casefold()))
    return rows


def summarize(themes, findings, as_of, wp_version):
    """Return the summary counts for a theme list."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    active = [theme for theme in themes if theme["active"]]
    inactive = [theme for theme in themes if not theme["active"]]
    installed_slugs = {normalize_slug(theme["slug"])
                       for theme in themes}
    parent_slugs = {normalize_slug(theme["parent_slug"])
                    for theme in themes if theme["parent_slug"]}
    parents = len(parent_slugs & installed_slugs)
    children = sum(1 for theme in themes if theme["parent_slug"])
    fallbacks = sum(1 for theme in themes
                    if is_fallback_slug(theme["slug"]))
    bad_data_rules = ("malformed-row", "missing-theme-slug",
                      "missing-theme-name", "invalid-version",
                      "invalid-date", "invalid-active",
                      "invalid-installs", "invalid-source",
                      "invalid-customizations")
    return {"themes": len(themes),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "active": len(active),
            "inactive": len(inactive),
            "parents": parents,
            "children": children,
            "fallback_themes": fallbacks,
            "inactive_themes": sum(
                1 for item in findings
                if item.rule == "inactive-theme"),
            "stale_themes": sum(
                1 for item in findings
                if item.rule == "stale-theme"),
            "updates_available": sum(
                1 for item in findings
                if item.rule == "update-available"),
            "missing_parents": sum(
                1 for item in findings
                if item.rule == "missing-parent"),
            "tested_up_to_lag": sum(
                1 for item in findings
                if item.rule == "tested-up-to-lag"),
            "requires_newer_wp": sum(
                1 for item in findings
                if item.rule == "requires-newer-wp"),
            "premium_no_update_source": sum(
                1 for item in findings
                if item.rule == "premium-no-update-source"),
            "duplicate_slugs": sum(
                1 for item in findings
                if item.rule == "duplicate-slug"),
            "no_fallback_theme": sum(
                1 for item in findings
                if item.rule == "no-fallback-theme"),
            "bad_data": sum(
                1 for item in findings
                if item.rule in bad_data_rules),
            "theme_table": theme_risk_table(themes, findings)}


def render_text(themes, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Themes: %(themes)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Active: %(active)d, inactive: %(inactive)d, "
                 "parents: %(parents)d, children: %(children)d, "
                 "fallback themes: %(fallback_themes)d" % summary)
    lines.append("Inactive themes: %(inactive_themes)d, stale "
                 "themes: %(stale_themes)d, updates available: "
                 "%(updates_available)d, missing parents: "
                 "%(missing_parents)d, tested-up-to lag: "
                 "%(tested_up_to_lag)d, requires newer WP: "
                 "%(requires_newer_wp)d, premium no update "
                 "source: %(premium_no_update_source)d, "
                 "duplicate slugs: %(duplicate_slugs)d, no "
                 "fallback theme: %(no_fallback_theme)d, bad "
                 "data: %(bad_data)d" % summary)
    lines.append("")
    lines.append("Theme risk table:")
    lines.append("%-26s %9s %6s %12s %8s %6s"
                 % ("theme", "version", "active", "updated",
                    "findings", "risk"))
    for row in summary["theme_table"]:
        version = ".".join(str(part) for part in row["version"]) \
            if row["version"] is not None else "(unknown)"
        updated = row["last_updated"].strftime("%Y-%m-%d") \
            if row["last_updated"] is not None else "(unknown)"
        lines.append("%-26s %9s %6s %12s %8d %6s"
                     % (truncate(row["theme"], 26),
                        truncate(version, 9),
                        "yes" if row["active"] else "no",
                        updated,
                        row["findings"],
                        row["risk"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All themes clean.")
    return "\n".join(lines) + "\n"


def render_json(themes, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    table = []
    for row in summary["theme_table"]:
        table.append({
            "theme": row["theme"],
            "slug": row["slug"],
            "version": ".".join(str(part) for part in row["version"])
                if row["version"] is not None else None,
            "active": row["active"],
            "last_updated": row["last_updated"].strftime("%Y-%m-%d")
                if row["last_updated"] is not None else None,
            "errors": row["errors"],
            "warnings": row["warnings"],
            "findings": row["findings"],
            "risk": row["risk"]})
    report["theme_table"] = table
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


def parse_version_arg(text):
    """Parse a WordPress version CLI argument."""
    parsed = parse_version(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            "%r is not a valid version number" % text)
    return parsed


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="wp-theme-doctor",
        description="Audit a WordPress theme inventory CSV "
                    "export for inactive themes, stale themes, "
                    "available updates, missing parent themes, "
                    "a lagging tested up to version, a missing "
                    "fallback theme, duplicate slugs, themes "
                    "requiring a newer WordPress, and premium "
                    "or custom themes with no update source.")
    parser.add_argument("csv_file", nargs="?",
                        default="-",
                        help="WordPress theme inventory CSV to "
                        "audit, or - to read from stdin "
                        "(default: -)")
    parser.add_argument("--stale-months", type=parse_int_arg,
                        default=DEFAULT_STALE_MONTHS,
                        help="a theme not updated in more than "
                        "this many months is flagged as stale "
                        "(default: 12)")
    parser.add_argument("--wp-version", type=parse_version_arg,
                        default=parse_version(DEFAULT_WP_VERSION),
                        help="installed WordPress version, used "
                        "for the tested up to and requires "
                        "checks (default: 7.1)")
    parser.add_argument("--allow-inactive", type=parse_int_arg,
                        default=DEFAULT_ALLOW_INACTIVE,
                        help="inactive themes allowed beyond the "
                        "active theme, its parent, and one "
                        "default fallback theme (default: 1)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last updated dates "
                        "against, for example 2026-12-06 "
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
    # January of year 1 is the earliest representable cutoff.
    max_months = (as_of.year - 1) * 12 + as_of.month - 1
    if args.stale_months > max_months:
        print("error: --stale-months cannot exceed %d for audit date %s"
              % (max_months, as_of.date()), file=sys.stderr)
        return 2
    try:
        handle = open_input(args.csv_file)
        close_handle = handle is not sys.stdin
        try:
            themes, findings = parse_csv(handle, as_of)
        finally:
            if close_handle:
                handle.close()
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    audit_findings = audit(themes, as_of,
                           stale_months=args.stale_months,
                           wp_version=args.wp_version,
                           allow_inactive=args.allow_inactive)
    findings.extend(audit_findings)
    summary = summarize(themes, findings, as_of, args.wp_version)
    if args.json:
        report = render_json(themes, findings, summary)
    else:
        report = render_text(themes, findings, summary)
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
