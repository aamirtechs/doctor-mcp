"""WordPress roles audit CLI.

Reads a WordPress roles CSV export (one row per role:
role slug, display name, user count, capabilities as a
semicolon-separated list, custom flag yes or no, created
date, last modified date) and audits it for the role
problems that WordPress hardening guides and role
editor plugin docs flag: custom roles holding a
dangerous capability, built-in roles drifted from the
WordPress core default capability sets, roles with
zero users, roles with no capabilities at all,
duplicate display names, custom roles whose slug
collides with a built-in slug, custom roles holding
near-admin numbers of capabilities, roles carrying
legacy level_0 to level_10 capabilities, custom roles
with zero users not modified in a long time, and an
administrator role with too many users, plus bad data
such as malformed rows, missing slugs, bad user
counts, bad custom flags, and unreadable dates, with
a per-role capability table showing each role against
its core default and a risk-ranked summary.

WordPress powers about 39 percent of all websites,
and custom roles are widespread: User Role Editor
alone has 700,000 plus active installs, Members
300,000 plus, and PublishPress Capabilities 90,000
plus. Roles are database state stored in the
wp_user_roles option, so they outlive the plugin
that created them, and audits keep finding that
nearly everyone is an Administrator because that was
the quickest way to make a permission error go away.
Role editor plugins edit roles live inside wp-admin
with a checkbox grid and never audit them, and
WP-CLI lists roles and capabilities but never judges
them, so this tool audits the roles export offline,
before anything is changed, and ranks which roles
are the risk.

Each problem is a finding with a subject (a role slug
or a row number), a rule name, a severity (error or
warning), and a message. Errors are dangerous
capabilities on custom roles, drift-added
capabilities on built-in roles, roles with zero
users, roles with no capabilities, duplicate display
names, slug collisions, and bad data; warnings are
drift-removed capabilities, near-admin custom roles,
legacy level capabilities, stale custom roles with
zero users, and too many administrator users.
--check exits 1 when any error is found, and
--strict also fails on warnings.

The built-in default capability sets are pinned to
WordPress 7.1.5 core and baked into this tool as
data. They were verified against the
populate_roles() definitions in WordPress core
(wp-admin/includes/schema.php in the WordPress
WordPress GitHub mirror, master branch, read
2026-12-08; the last populate_roles_* function is
populate_roles_300 from WordPress 3.0, so the
definitions have not changed since) and cross
checked against the WordPress 7.1.5 map at
wpdeveloper.ca/blog/wordpress-user-roles, which
counts the same sets from the same source:
Administrator 50 real capabilities, Editor 26,
Author 7, Contributor 3, Subscriber 1. The legacy
level_* entries are not part of those sets: an
Administrator carries level_0 to level_10, an
Editor level_0 to level_7, an Author level_0 to
level_2, a Contributor level_0 and level_1, and a
Subscriber level_0, which is why published counts
disagree. The 17 dangerous capabilities are
install_plugins, activate_plugins, edit_plugins,
delete_plugins, install_themes, activate_themes,
edit_themes, delete_themes, create_users,
delete_users, promote_users, remove_users,
manage_options, unfiltered_html, unfiltered_upload,
update_core, and edit_files.

Judgment calls, all documented here and in the README
and CHANGELOG:

* A dangerous capability held by a built-in role as
  part of its core default NEVER fires the
  dangerous-capability check: an Editor holding
  unfiltered_html passes, since core grants it. The
  same capability on a custom role fails. A built-in
  role holding a dangerous capability outside its
  core default does not fire the dangerous check
  either; it fires drift-added instead, which is
  also an error and names the capability.
* Drift is judged against the real capabilities
  only. The legacy level_* entries are excluded
  from the drift comparison and are reported by the
  legacy check instead, so a built-in role that
  lists its usual level entries is not flagged as
  drifted for them.
* A built-in role with an extra capability fires one
  drift-added error per extra capability, naming
  it. A built-in role missing a core capability
  fires one drift-removed warning per missing
  capability, naming it. A built-in role holding
  exactly its core default set passes.
* A role with zero users is an error, for built-in
  and custom roles alike. A role with no real
  capabilities at all is an error, for built-in and
  custom roles alike; a role holding only legacy
  level entries counts as having no capabilities.
* Duplicate display names are compared
  case-insensitively with whitespace collapsed, so
  "Shop Manager" and "SHOP MANAGER" are duplicates.
  One finding is reported per role after the first
  in file order, naming the role it duplicates.
* A custom role whose slug is one of the five
  built-in slugs (administrator, editor, author,
  contributor, subscriber) is a slug-collision
  error. A role is built-in when its custom flag
  says no; a role is custom when its custom flag
  says yes. A custom flag of no with a slug that
  is not one of the five built-in slugs has no core
  default to compare against, so the drift check
  is skipped for it.
* A near-admin custom role is a custom role holding
  at least --near-admin-caps (default 40) distinct
  non-legacy capabilities, so exactly 40 warns and
  39 passes. Built-in roles are never flagged
  here, even though an Administrator holds 50.
* A legacy level capability is any of level_0 to
  level_10. One warning is reported per role,
  listing the legacy capabilities it carries.
  level_10 alone warns, it never errors.
* A stale custom role is a custom role with zero
  users whose last modified date is more than
  --stale-days (default 365) days before --as-of,
  so a role modified exactly 365 days before
  --as-of passes and one modified 366 days before
  warns. A role with users, a built-in role, or a
  role with no modified date recorded is never
  flagged here.
* Too many administrators is the built-in
  administrator role holding more than --max-admins
  (default 5) users, so exactly 5 passes and 6
  warns. A custom role that collides with the
  administrator slug is not counted here; it is
  reported as a slug collision instead.
* The custom flag accepts yes, y, true, and 1 as
  custom, and no, n, false, and 0 as built-in,
  case-insensitively. A blank custom flag is
  inferred from the slug: a built-in slug means
  built-in, any other slug means custom.
* Capability names are lowercased, stripped, and
  deduplicated, so "Read; read" counts as one
  capability. The capabilities column is a
  semicolon-separated list; an empty list means the
  role grants nothing.
* --as-of is the audit reference time. A date-only
  value means midnight UTC at the start of that
  day, so use the day after your last export date,
  for example --as-of 2026-12-06 for an export
  ending 2026-12-05. A role modified after --as-of
  is not stale.
* Rows with the wrong number of fields, no slug, a
  user count that is not a whole number, a custom
  flag that is not yes or no, or an unreadable
  created or modified date are reported as bad-data
  errors and skipped, one finding each, so one bad
  row never crashes the run. A row with a blank
  display name uses its slug as the display name.
  A row with a blank user count is a bad-data error.
* Dates are parsed defensively: ISO 8601 with or
  without a timezone, plus common day/month/year
  forms. A naive date is read as UTC.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 wp_role_doctor.py examples/sample.csv
    python3 wp_role_doctor.py roles.csv --as-of 2026-12-06
    python3 wp_role_doctor.py roles.csv --json --check
    cat roles.csv | python3 wp_role_doctor.py
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timedelta, timezone

__version__ = "1.0.0"

DEFAULT_STALE_DAYS = 365
DEFAULT_NEAR_ADMIN_CAPS = 40
DEFAULT_MAX_ADMINS = 5

DANGEROUS_CAPABILITIES = frozenset((
    "install_plugins", "activate_plugins", "edit_plugins",
    "delete_plugins", "install_themes", "activate_themes",
    "edit_themes", "delete_themes", "create_users",
    "delete_users", "promote_users", "remove_users",
    "manage_options", "unfiltered_html", "unfiltered_upload",
    "update_core", "edit_files"))

LEGACY_CAPABILITIES = frozenset(
    "level_%d" % number for number in range(11))

# WordPress 7.1.5 core default capability sets, from
# populate_roles() in wp-admin/includes/schema.php.
# Real capabilities only; the legacy level_* entries
# are listed separately below and are not part of
# these sets.
BUILTIN_ROLES = {
    "administrator": frozenset((
        "activate_plugins", "create_users",
        "delete_others_pages", "delete_others_posts",
        "delete_pages", "delete_plugins",
        "delete_private_pages", "delete_private_posts",
        "delete_published_pages", "delete_published_posts",
        "delete_posts", "delete_themes", "delete_users",
        "edit_dashboard", "edit_files", "edit_others_pages",
        "edit_others_posts", "edit_pages", "edit_plugins",
        "edit_posts", "edit_private_pages",
        "edit_private_posts", "edit_published_pages",
        "edit_published_posts", "edit_theme_options",
        "edit_themes", "edit_users", "export", "import",
        "install_plugins", "install_themes", "list_users",
        "manage_categories", "manage_links",
        "manage_options", "moderate_comments",
        "promote_users", "publish_pages", "publish_posts",
        "read", "read_private_pages", "read_private_posts",
        "remove_users", "switch_themes", "unfiltered_html",
        "unfiltered_upload", "update_core",
        "update_plugins", "update_themes", "upload_files")),
    "editor": frozenset((
        "delete_others_pages", "delete_others_posts",
        "delete_pages", "delete_private_pages",
        "delete_private_posts", "delete_published_pages",
        "delete_published_posts", "delete_posts",
        "edit_others_pages", "edit_others_posts",
        "edit_pages", "edit_private_pages",
        "edit_private_posts", "edit_published_pages",
        "edit_published_posts", "edit_posts",
        "manage_categories", "manage_links",
        "moderate_comments", "publish_pages",
        "publish_posts", "read", "read_private_pages",
        "read_private_posts", "unfiltered_html",
        "upload_files")),
    "author": frozenset((
        "delete_posts", "delete_published_posts",
        "edit_posts", "edit_published_posts",
        "publish_posts", "read", "upload_files")),
    "contributor": frozenset((
        "delete_posts", "edit_posts", "read")),
    "subscriber": frozenset(("read",)),
}

# Legacy level_* entries each built-in role carries in
# core, from the same populate_roles() source. They
# grant nothing and are reported by the legacy check,
# never by the drift check.
BUILTIN_LEVELS = {
    "administrator": frozenset(
        "level_%d" % number for number in range(11)),
    "editor": frozenset(
        "level_%d" % number for number in range(8)),
    "author": frozenset(
        "level_%d" % number for number in range(3)),
    "contributor": frozenset(("level_0", "level_1")),
    "subscriber": frozenset(("level_0",)),
}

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

CUSTOM_TRUE_VALUES = ("yes", "y", "true", "1")
CUSTOM_FALSE_VALUES = ("no", "n", "false", "0")


class Finding:
    """One audit finding for one role or row."""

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


def parse_int_arg(text):
    """Parse a positive integer CLI argument."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a valid whole number" % text)
    if value < 1:
        raise argparse.ArgumentTypeError(
            "value must be at least 1")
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


def normalize_display_name(name):
    """Normalize a display name for comparison."""
    return " ".join(name.strip().casefold().split())


def parse_capabilities(text):
    """Parse a semicolon-separated capability list.

    Names are lowercased, stripped, and deduplicated,
    so "Read; read" counts as one capability. An empty
    string means the role grants nothing.
    """
    caps = set()
    for part in text.split(";"):
        cap = part.strip().lower()
        if cap:
            caps.add(cap)
    return caps


def real_capabilities(caps):
    """Return the non-legacy capabilities in a set."""
    return set(caps) - LEGACY_CAPABILITIES


def parse_custom_flag(text, slug):
    """Parse a custom flag value into True or False.

    Accepts yes, y, true, and 1 as custom, and no, n,
    false, and 0 as built-in, case-insensitively. A
    blank value is inferred from the slug: a built-in
    slug means built-in, any other slug means custom.
    Returns None for a value that is neither, so the
    caller can report it instead of crashing.
    """
    if text is None:
        return slug.lower() not in BUILTIN_ROLES
    lowered = text.strip().lower()
    if not lowered:
        return slug.lower() not in BUILTIN_ROLES
    if lowered in CUSTOM_TRUE_VALUES:
        return True
    if lowered in CUSTOM_FALSE_VALUES:
        return False
    return None


def parse_user_count(text):
    """Parse a user count into a whole number, or None.

    Returns None for a blank value or a value that is
    not a whole number, so the caller can report it
    instead of crashing.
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


def parse_csv(handle):
    """Parse a WordPress roles CSV export.

    Returns (roles, findings). Each role is a dict with
    the slug, display name, user count, capability set,
    custom flag, created date, last modified date, and
    file line number. Rows with the wrong number of
    fields, no slug, a user count that is not a whole
    number, a custom flag that is not yes or no, or an
    unreadable created or modified date are reported
    as errors and skipped, never a crash. A UTF-8 BOM
    header is handled. Extra columns are ignored. Only
    the slug and capabilities columns are required;
    the other columns are optional, and the checks that
    need a missing column are skipped.
    """
    findings = []
    roles = []
    reader = csv.reader(handle)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("input is empty, no header row found")
    except csv.Error as exc:
        raise ValueError("input is not a readable CSV file: %s" % exc)
    header = [name.strip().lstrip("\ufeff") for name in header]
    slug_column = find_column(
        header, ("role", "slug", "role_slug"))
    display_column = find_column(
        header, ("display_name", "name", "display name"))
    users_column = find_column(
        header, ("user_count", "users", "user count"))
    caps_column = find_column(
        header, ("capabilities", "caps", "capability"))
    custom_column = find_column(
        header, ("custom", "is_custom"))
    created_column = find_column(
        header, ("created", "created_date", "created date"))
    modified_column = find_column(
        header, ("last_modified", "modified", "modified_date",
                 "last modified", "last_modified_date"))
    for column, label in (
            (slug_column, "role"),
            (caps_column, "capabilities")):
        if column is None:
            raise ValueError(
                "input has no %s column (header is: %s)"
                % (label, ", ".join(header)))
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
        slug = cells[slug_column]
        if not slug:
            findings.append(Finding(
                subject, "missing-slug", "error",
                "row has no role slug, so it was skipped"))
            continue
        user_count = None
        if users_column is not None:
            user_count = parse_user_count(cells[users_column])
            if user_count is None:
                findings.append(Finding(
                    subject, "invalid-user-count", "error",
                    "user count %r is not a whole number, so "
                    "the row was skipped" % cells[users_column]))
                continue
        custom = None
        if custom_column is not None:
            custom = parse_custom_flag(cells[custom_column], slug)
            if custom is None:
                findings.append(Finding(
                    subject, "invalid-custom", "error",
                    "custom flag %r is not yes or no, so the "
                    "row was skipped" % cells[custom_column]))
                continue
        if custom is None:
            custom = slug.lower() not in BUILTIN_ROLES
        created = None
        if created_column is not None:
            raw_created = cells[created_column]
            if raw_created:
                created = parse_date(raw_created)
                if created is None:
                    findings.append(Finding(
                        subject, "invalid-created-date", "error",
                        "created date %r is not a readable "
                        "date, so the row was skipped"
                        % raw_created))
                    continue
        modified = None
        if modified_column is not None:
            raw_modified = cells[modified_column]
            if raw_modified:
                modified = parse_date(raw_modified)
                if modified is None:
                    findings.append(Finding(
                        subject, "invalid-modified-date", "error",
                        "last modified date %r is not a "
                        "readable date, so the row was skipped"
                        % raw_modified))
                    continue
        display_name = (cells[display_column]
                        if display_column else "")
        if not display_name:
            display_name = slug
        roles.append({
            "slug": slug,
            "display_name": display_name,
            "user_count": user_count,
            "capabilities": parse_capabilities(cells[caps_column]),
            "custom": custom,
            "created": created,
            "modified": modified,
            "line": line_number})
    return roles, findings


def is_builtin(role):
    """Return True when a role is a built-in core role."""
    return (not role["custom"]
            and role["slug"].lower() in BUILTIN_ROLES)


def check_dangerous_capabilities(roles):
    """Flag custom roles holding a dangerous capability.

    A dangerous capability held by a built-in role as
    part of its core default never fires here, and a
    dangerous capability held by a built-in role
    outside its default is reported as drift-added
    instead. One finding is reported per role per
    dangerous capability, naming it.
    """
    findings = []
    for role in roles:
        if not role["custom"]:
            continue
        held = sorted(
            real_capabilities(role["capabilities"])
            & DANGEROUS_CAPABILITIES)
        for cap in held:
            findings.append(Finding(
                role["slug"], "dangerous-capability", "error",
                "custom role %s holds dangerous capability "
                "%s, so remove it unless the role genuinely "
                "needs it" % (role["slug"], cap),
                line=role["line"]))
    return findings


def check_drift(roles):
    """Flag built-in roles drifted from the core default.

    An extra capability fires one drift-added error
    per capability, naming it. A missing core
    capability fires one drift-removed warning per
    capability, naming it. Legacy level entries are
    excluded from the comparison.
    """
    findings = []
    for role in roles:
        if not is_builtin(role):
            continue
        default = BUILTIN_ROLES[role["slug"].lower()]
        held = real_capabilities(role["capabilities"])
        for cap in sorted(held - default):
            findings.append(Finding(
                role["slug"], "drift-added", "error",
                "built-in role %s has extra capability %s "
                "that WordPress core does not grant it, so "
                "check which plugin or edit added it and "
                "remove it" % (role["slug"], cap),
                line=role["line"]))
        for cap in sorted(default - held):
            findings.append(Finding(
                role["slug"], "drift-removed", "warning",
                "built-in role %s is missing core "
                "capability %s, so check whether a plugin "
                "or edit removed it and restore it if the "
                "role should match core"
                % (role["slug"], cap),
                line=role["line"]))
    return findings


def check_zero_users(roles):
    """Flag roles with no users."""
    findings = []
    for role in roles:
        if role["user_count"] is None:
            continue
        if role["user_count"] == 0:
            findings.append(Finding(
                role["slug"], "zero-users", "error",
                "role %s has no users, so remove it or "
                "assign it to someone if it is still needed"
                % role["slug"],
                line=role["line"]))
    return findings


def check_no_capabilities(roles):
    """Flag roles with no real capabilities at all.

    A role holding only legacy level entries counts
    as having no capabilities.
    """
    findings = []
    for role in roles:
        if not real_capabilities(role["capabilities"]):
            findings.append(Finding(
                role["slug"], "no-capabilities", "error",
                "role %s grants no capabilities at all, so "
                "remove it or give it the capabilities it "
                "needs" % role["slug"],
                line=role["line"]))
    return findings


def check_duplicate_display_names(roles):
    """Flag roles sharing a display name, ignoring case.

    One finding is reported per role after the first
    in file order, naming the role it duplicates.
    """
    findings = []
    seen = {}
    for role in roles:
        key = normalize_display_name(role["display_name"])
        if key in seen:
            findings.append(Finding(
                role["slug"], "duplicate-display-name", "error",
                "role %s has the same display name as role "
                "%s, so rename one of them to stop the role "
                "picker showing two identical names"
                % (role["slug"], seen[key]),
                line=role["line"]))
        else:
            seen[key] = role["slug"]
    return findings


def check_slug_collisions(roles):
    """Flag custom roles using a built-in slug."""
    findings = []
    for role in roles:
        if role["custom"] and role["slug"].lower() in BUILTIN_ROLES:
            findings.append(Finding(
                role["slug"], "slug-collision", "error",
                "custom role %s uses the slug of the "
                "built-in %s role, so rename it; a custom "
                "role must not shadow a built-in slug"
                % (role["slug"], role["slug"].lower()),
                line=role["line"]))
    return findings


def check_near_admin(roles, near_admin_caps):
    """Flag custom roles holding near-admin capability counts."""
    findings = []
    for role in roles:
        if not role["custom"]:
            continue
        count = len(real_capabilities(role["capabilities"]))
        if count >= near_admin_caps:
            findings.append(Finding(
                role["slug"], "near-admin", "warning",
                "custom role %s holds %d capabilities, at "
                "least the --near-admin-caps threshold of "
                "%d, so it is close to an administrator and "
                "should be split or trimmed"
                % (role["slug"], count, near_admin_caps),
                line=role["line"]))
    return findings


def check_legacy_levels(roles):
    """Flag roles carrying legacy level capabilities.

    One warning is reported per role, listing the
    legacy capabilities it carries.
    """
    findings = []
    for role in roles:
        held = sorted(
            set(role["capabilities"]) & LEGACY_CAPABILITIES)
        if held:
            findings.append(Finding(
                role["slug"], "legacy-level", "warning",
                "role %s carries legacy capabilities %s, "
                "which grant nothing since WordPress 2.0, "
                "so remove them to stop the counts "
                "disagreeing"
                % (role["slug"], ", ".join(held)),
                line=role["line"]))
    return findings


def check_stale_custom_roles(roles, as_of, stale_days):
    """Flag custom roles with zero users not modified in a while.

    A role modified exactly stale-days before --as-of
    passes; one modified a day earlier warns.
    """
    findings = []
    for role in roles:
        if not role["custom"]:
            continue
        if role["user_count"] is None or role["user_count"] != 0:
            continue
        if role["modified"] is None:
            continue
        age = (as_of - role["modified"]).days
        if age > stale_days:
            findings.append(Finding(
                role["slug"], "stale-custom-role", "warning",
                "custom role %s has no users and was last "
                "modified %s, more than %d days ago, so "
                "remove it"
                % (role["slug"],
                   role["modified"].strftime("%Y-%m-%d"),
                   stale_days),
                line=role["line"]))
    return findings


def check_too_many_admins(roles, max_admins):
    """Flag the built-in administrator role with too many users."""
    findings = []
    for role in roles:
        if not is_builtin(role):
            continue
        if role["slug"].lower() != "administrator":
            continue
        if role["user_count"] is None:
            continue
        if role["user_count"] > max_admins:
            findings.append(Finding(
                role["slug"], "too-many-admins", "warning",
                "administrator role has %d users, more than "
                "the --max-admins limit of %d, so move the "
                "extra users to a lower role"
                % (role["user_count"], max_admins),
                line=role["line"]))
    return findings


def audit(roles, as_of,
          stale_days=DEFAULT_STALE_DAYS,
          near_admin_caps=DEFAULT_NEAR_ADMIN_CAPS,
          max_admins=DEFAULT_MAX_ADMINS):
    """Audit parsed roles and return findings."""
    findings = []
    findings.extend(check_dangerous_capabilities(roles))
    findings.extend(check_drift(roles))
    findings.extend(check_zero_users(roles))
    findings.extend(check_no_capabilities(roles))
    findings.extend(check_duplicate_display_names(roles))
    findings.extend(check_slug_collisions(roles))
    findings.extend(check_near_admin(roles, near_admin_caps))
    findings.extend(check_legacy_levels(roles))
    findings.extend(check_stale_custom_roles(roles, as_of,
                                             stale_days))
    findings.extend(check_too_many_admins(roles, max_admins))
    return findings


def role_table(roles, findings):
    """Return the risk-ranked per-role capability table rows.

    One row per role, ranked by errors largest first,
    then warnings largest first, then slug. Each row
    carries the user count, the distinct non-legacy
    capability count, the core default count for a
    built-in role (None for a custom role), the added
    and removed capability counts against the default
    (None for a custom role), the dangerous
    capability finding count, and a risk label: high
    when any error is present, medium when only
    warnings are present, and clean when there are no
    findings.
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
    for role in roles:
        slug = role["slug"]
        errors, warnings = counts.get(role["line"], (0, 0))
        if errors > 0:
            risk = "high"
        elif warnings > 0:
            risk = "medium"
        else:
            risk = "clean"
        if is_builtin(role):
            default = BUILTIN_ROLES[slug.lower()]
            held = real_capabilities(role["capabilities"])
            core = len(default)
            added = len(held - default)
            removed = len(default - held)
        else:
            core = None
            added = None
            removed = None
        dangerous = sum(
            1 for item in findings
            if item.line == role["line"]
            and item.rule == "dangerous-capability")
        rows.append({
            "slug": slug,
            "display_name": role["display_name"],
            "users": role["user_count"],
            "caps": len(real_capabilities(role["capabilities"])),
            "core": core,
            "added": added,
            "removed": removed,
            "dangerous": dangerous,
            "errors": errors,
            "warnings": warnings,
            "findings": errors + warnings,
            "risk": risk})
    rows.sort(key=lambda item: (-item["errors"],
                                -item["warnings"],
                                item["slug"].casefold()))
    return rows


def summarize(roles, findings):
    """Return the summary counts for a roles list."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    distinct_caps = set()
    for role in roles:
        distinct_caps |= real_capabilities(role["capabilities"])
    bad_data_rules = ("malformed-row", "missing-slug",
                      "invalid-user-count", "invalid-custom",
                      "invalid-created-date",
                      "invalid-modified-date")
    return {"roles": len(roles),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "total_users": sum(
                role["user_count"] for role in roles
                if role["user_count"] is not None),
            "custom_roles": sum(
                1 for role in roles if role["custom"]),
            "builtin_roles": sum(
                1 for role in roles if is_builtin(role)),
            "distinct_capabilities": len(distinct_caps),
            "dangerous_capabilities": sum(
                1 for item in findings
                if item.rule == "dangerous-capability"),
            "drift_added": sum(
                1 for item in findings
                if item.rule == "drift-added"),
            "drift_removed": sum(
                1 for item in findings
                if item.rule == "drift-removed"),
            "zero_users": sum(
                1 for item in findings
                if item.rule == "zero-users"),
            "no_capabilities": sum(
                1 for item in findings
                if item.rule == "no-capabilities"),
            "duplicate_display_names": sum(
                1 for item in findings
                if item.rule == "duplicate-display-name"),
            "slug_collisions": sum(
                1 for item in findings
                if item.rule == "slug-collision"),
            "near_admin": sum(
                1 for item in findings
                if item.rule == "near-admin"),
            "legacy_levels": sum(
                1 for item in findings
                if item.rule == "legacy-level"),
            "stale_custom_roles": sum(
                1 for item in findings
                if item.rule == "stale-custom-role"),
            "too_many_admins": sum(
                1 for item in findings
                if item.rule == "too-many-admins"),
            "bad_data": sum(
                1 for item in findings
                if item.rule in bad_data_rules),
            "role_table": role_table(roles, findings)}


def format_count(value):
    """Format a table count, with None shown as a dash."""
    if value is None:
        return "-"
    return str(value)


def render_text(roles, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Roles: %(roles)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Users: %(total_users)d, custom roles: "
                 "%(custom_roles)d, built-in roles: "
                 "%(builtin_roles)d, distinct capabilities: "
                 "%(distinct_capabilities)d" % summary)
    lines.append("Dangerous capabilities: "
                 "%(dangerous_capabilities)d, drift added: "
                 "%(drift_added)d, drift removed: "
                 "%(drift_removed)d, zero users: %(zero_users)d, "
                 "no capabilities: %(no_capabilities)d, "
                 "duplicate display names: "
                 "%(duplicate_display_names)d, slug collisions: "
                 "%(slug_collisions)d, near-admin roles: "
                 "%(near_admin)d, legacy levels: "
                 "%(legacy_levels)d, stale custom roles: "
                 "%(stale_custom_roles)d, too many admins: "
                 "%(too_many_admins)d, bad data: %(bad_data)d"
                 % summary)
    lines.append("")
    lines.append("Role capability table:")
    lines.append("%-16s %-16s %5s %4s %4s %5s %7s %9s %8s %6s"
                 % ("slug", "display name", "users", "caps",
                    "core", "added", "removed", "dangerous",
                    "findings", "risk"))
    for row in summary["role_table"]:
        lines.append("%-16s %-16s %5s %4d %4s %5s %7s %9d %8d %6s"
                     % (truncate(row["slug"], 16),
                        truncate(row["display_name"], 16),
                        format_count(row["users"]),
                        row["caps"],
                        format_count(row["core"]),
                        format_count(row["added"]),
                        format_count(row["removed"]),
                        row["dangerous"],
                        row["findings"], row["risk"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All roles clean.")
    return "\n".join(lines) + "\n"


def render_json(roles, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="wp-role-doctor",
        description="Audit a WordPress roles CSV export "
                    "for custom roles holding a dangerous "
                    "capability, built-in roles drifted from "
                    "the WordPress core default capability "
                    "sets, roles with zero users, roles with "
                    "no capabilities, duplicate display "
                    "names, custom roles colliding with a "
                    "built-in slug, near-admin custom roles, "
                    "legacy level capabilities, stale custom "
                    "roles with zero users, and an "
                    "administrator role with too many users.")
    parser.add_argument("csv_file", nargs="?",
                        default="-",
                        help="WordPress roles CSV to audit, or "
                        "- to read from stdin (default: -)")
    parser.add_argument("--stale-days",
                        type=parse_nonneg_int_arg,
                        default=DEFAULT_STALE_DAYS,
                        help="days since the last modification "
                        "after which a custom role with zero "
                        "users counts as stale (default: 365)")
    parser.add_argument("--near-admin-caps",
                        type=parse_int_arg,
                        default=DEFAULT_NEAR_ADMIN_CAPS,
                        help="capabilities held by a custom "
                        "role that count as near-admin "
                        "(default: 40)")
    parser.add_argument("--max-admins",
                        type=parse_nonneg_int_arg,
                        default=DEFAULT_MAX_ADMINS,
                        help="users on the administrator role "
                        "above which it counts as too many "
                        "(default: 5)")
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
    try:
        handle = open_input(args.csv_file)
        close_handle = handle is not sys.stdin
        try:
            roles, findings = parse_csv(handle)
        finally:
            if close_handle:
                handle.close()
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    audit_findings = audit(
        roles, as_of,
        stale_days=args.stale_days,
        near_admin_caps=args.near_admin_caps,
        max_admins=args.max_admins)
    findings.extend(audit_findings)
    summary = summarize(roles, findings)
    if args.json:
        report = render_json(roles, findings, summary)
    else:
        report = render_text(roles, findings, summary)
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
