"""WordPress multisite users audit CLI.

Reads a WordPress multisite users CSV export (one row per
network user: username, email, sites and roles per site,
super admin flag, last login, registered date) and audits
it for the account problems that pile up on a network:
network accounts with no role on any site, users who are
super admin, sites with no administrator, sites with too
many administrators, users who never logged in, users
with different roles on different sites, duplicate emails
across the network, and bad data such as malformed rows,
invalid emails, invalid roles, and bad dates. It also
prints a per-site table and a per-role table, so a network
admin can see at a glance where the admins sit and which
roles are actually in use.

A multisite network account is only an identity record
until it is added to a site with a role. Guides advise
auditing roles regularly because temporary administrators
remain administrators and old accounts stay active, and
user permission problems are among the most common
multisite issues. User Role Editor manages roles live
inside WordPress and WP-CLI can list users, but no free
offline CLI audits an exported multisite users file for
role-less accounts, admin sprawl, and sites with no
admin.

Each problem is a finding with a user (or a site, or
"network" for network level findings), a rule name, a
severity (error or warning), and a message. Errors are
accounts or sites that are broken or unsafe; warnings
are patterns worth investigating. --check exits 1 when
any error is found, and --strict also fails on warnings.

Dates use plain calendar days, so a last login exactly
stale-days old is not stale, and a last login one day
older is. A bad row is reported as a finding and the row
is still audited on the fields that did parse, so one bad
row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 wp_multisite_doctor.py examples/multisite-users.csv
    python3 wp_multisite_doctor.py multisite-users.csv --json --check
    python3 wp_multisite_doctor.py multisite-users.csv --as-of 2026-11-18 --stale-days 90
"""

import argparse
import csv
import json
import re
import sys
from datetime import date, datetime, timezone

__version__ = "1.0.0"

DEFAULT_STALE_DAYS = 180
DEFAULT_MAX_ADMINS = 3

VALID_ROLES = ("administrator", "editor", "author", "contributor",
               "subscriber", "shop_manager", "customer")

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


class Finding:
    """One audit finding for one user, site, or the network."""

    def __init__(self, subject, rule, severity, message):
        self.subject = subject
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"subject": self.subject, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.subject, self.message)


def parse_bool(text):
    """Parse a yes/no flag, returning True, False, or None.

    Accepts yes, true, 1, and y as True, and no, false, 0,
    and n as False. An empty value returns None, and any
    other value returns None as well, so the caller can
    report it as invalid.
    """
    if text is None:
        return None
    raw = text.strip().lower()
    if raw == "":
        return None
    if raw in ("yes", "true", "1", "y"):
        return True
    if raw in ("no", "false", "0", "n"):
        return False
    return None


def parse_date(text):
    """Parse a date string into a date, or None.

    Accepts ISO dates (2026-11-18), slash dates, and ISO
    datetimes. Returns None for an empty string or a value
    that matches no known form.
    """
    if text is None:
        return None
    raw = text.strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).date()
    except ValueError:
        pass
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_sites(text):
    """Parse a sites cell into a list of (site, role) pairs.

    The cell holds semicolon separated site:role pairs, for
    example "main:administrator;shop:editor". Returns
    (pairs, bad_entries). A pair with no colon, an empty
    site, or an empty role is bad and is reported in
    bad_entries instead of pairs.
    """
    pairs = []
    bad = []
    if text is None:
        return pairs, bad
    raw = text.strip()
    if not raw:
        return pairs, bad
    for part in raw.split(";"):
        entry = part.strip()
        if not entry:
            continue
        if ":" not in entry:
            bad.append(entry)
            continue
        site, role = entry.split(":", 1)
        site = site.strip()
        role = role.strip().lower()
        if not site or not role:
            bad.append(entry)
            continue
        pairs.append((site, role))
    return pairs, bad


def parse_csv(path, as_of):
    """Parse a multisite users CSV export.

    Returns (users, findings). Each user is a dict with the
    username, email, list of valid (site, role) pairs, super
    admin flag, last login date, and registered date. Rows
    with the wrong number of fields, or with no username,
    are reported as findings and skipped, never a crash. A
    UTF-8 BOM header is handled. Extra columns are ignored.
    """
    findings = []
    users = []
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
        username_column = find_column(
            header, ("username", "user_login", "user", "login"))
        if username_column is None:
            raise ValueError(
                "%s has no username column (header is: %s)"
                % (path, ", ".join(header)))
        email_column = find_column(header, ("email", "user_email"))
        sites_column = find_column(
            header, ("sites", "site_roles", "sites_and_roles",
                     "roles"))
        super_admin_column = find_column(
            header, ("super_admin", "is_super_admin", "superadmin",
                     "is_superadmin"))
        last_login_column = find_column(
            header, ("last_login", "last_login_date", "last_seen",
                     "last_active"))
        registered_column = find_column(
            header, ("registered", "registered_date",
                     "user_registered", "created", "created_date"))
        seen_usernames = set()
        seen_emails = set()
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
            username = cells[username_column]
            if not username:
                findings.append(Finding(
                    "row %d" % line_number, "empty-username",
                    "error", "row has no username, so the row "
                    "was skipped"))
                continue
            key = username.lower()
            if key in seen_usernames:
                findings.append(Finding(
                    username, "duplicate-username", "error",
                    "username appears more than once in the "
                    "network, so the rows may be the same "
                    "account exported twice"))
            else:
                seen_usernames.add(key)
            user = {"username": username,
                    "email": "",
                    "sites": [],
                    "sites_raw": "",
                    "super_admin": False,
                    "last_login": None,
                    "last_login_raw": "",
                    "registered": None,
                    "registered_raw": "",
                    "line": line_number}
            if email_column is not None:
                email = cells[email_column]
                user["email"] = email
                if email:
                    if not EMAIL_PATTERN.match(email):
                        findings.append(Finding(
                            username, "invalid-email", "error",
                            "email %r is not a readable email "
                            "address" % email))
                    else:
                        email_key = email.lower()
                        if email_key in seen_emails:
                            findings.append(Finding(
                                username, "duplicate-email", "error",
                                "email %s is already used by "
                                "another network account, so the "
                                "two rows may be the same person"
                                % email))
                        else:
                            seen_emails.add(email_key)
            if sites_column is not None:
                raw = cells[sites_column]
                user["sites_raw"] = raw
                pairs, bad = parse_sites(raw)
                for entry in bad:
                    findings.append(Finding(
                        username, "invalid-site-entry", "error",
                        "site entry %r is not a site:role pair "
                        "(use main:administrator)" % entry))
                seen_sites = set()
                for site, role in pairs:
                    site_key = site.lower()
                    if site_key in seen_sites:
                        findings.append(Finding(
                            username, "duplicate-site", "error",
                            "site %s appears more than once for "
                            "this user, so one of the roles may "
                            "be stale" % site))
                        continue
                    seen_sites.add(site_key)
                    if role not in VALID_ROLES:
                        findings.append(Finding(
                            username, "invalid-role", "error",
                            "role %r on site %s is not a known "
                            "WordPress role" % (role, site))
                        )
                        continue
                    user["sites"].append((site, role))
            if super_admin_column is not None:
                raw = cells[super_admin_column]
                if raw.strip():
                    value = parse_bool(raw)
                    if value is None:
                        findings.append(Finding(
                            username, "invalid-flag", "error",
                            "super_admin %r is not a yes or no "
                            "value" % raw))
                    else:
                        user["super_admin"] = value
            if last_login_column is not None:
                raw = cells[last_login_column]
                user["last_login_raw"] = raw
                if raw:
                    parsed = parse_date(raw)
                    if parsed is None:
                        findings.append(Finding(
                            username, "invalid-date", "error",
                            "last_login %r is not a readable date "
                            "(use 2026-11-18)" % raw))
                    else:
                        user["last_login"] = parsed
            if registered_column is not None:
                raw = cells[registered_column]
                user["registered_raw"] = raw
                if raw:
                    parsed = parse_date(raw)
                    if parsed is None:
                        findings.append(Finding(
                            username, "invalid-date", "error",
                            "registered %r is not a readable date "
                            "(use 2026-11-18)" % raw))
                    else:
                        user["registered"] = parsed
            users.append(user)
    return users, findings


def audit(users, as_of, stale_days=DEFAULT_STALE_DAYS,
          max_admins=DEFAULT_MAX_ADMINS):
    """Audit parsed users and return a list of findings.

    User level rules run first, then the per-site rules
    (sites with no administrator, sites with too many
    administrators) run over the sites found in the file.
    """
    findings = []
    today = as_of.date()
    sites = {}
    for user in users:
        username = user["username"]
        roles = set(role for _site, role in user["sites"])
        if not user["sites"] and not user["super_admin"]:
            findings.append(Finding(
                username, "no-role", "error",
                "network account has no role on any site, so "
                "it can use nothing on the network"))
        if user["super_admin"]:
            findings.append(Finding(
                username, "super-admin", "warning",
                "user is a super admin with full control over "
                "the whole network, review whether that access "
                "is still needed"))
        if len(roles) > 1:
            findings.append(Finding(
                username, "different-roles", "warning",
                "user has different roles on different sites "
                "(%s), so the lowest role may be the intended "
                "one" % ", ".join(sorted(roles))))
        if user["last_login"] is None:
            if user["last_login_raw"] == "":
                findings.append(Finding(
                    username, "never-logged-in", "warning",
                    "user has never logged in, so the account "
                    "may be unused"))
        else:
            if user["last_login"] > today:
                findings.append(Finding(
                    username, "future-login", "warning",
                    "last login %s is after the as-of date %s, "
                    "so the date may be wrong"
                    % (user["last_login"].isoformat(),
                       today.isoformat())))
            else:
                age = (today - user["last_login"]).days
                if age > stale_days:
                    findings.append(Finding(
                        username, "stale-login", "warning",
                        "last login was %s, %.1f days ago, "
                        "longer than the %d day stale limit"
                        % (user["last_login"].isoformat(),
                           float(age), stale_days)))
        if user["registered"] is not None \
                and user["registered"] > today:
            findings.append(Finding(
                username, "future-registered", "warning",
                "registered date %s is after the as-of date "
                "%s, so the date may be wrong"
                % (user["registered"].isoformat(),
                   today.isoformat())))
        for site, role in user["sites"]:
            entry = sites.setdefault(site, {"users": set(),
                                            "admins": 0})
            entry["users"].add(username.lower())
            if role == "administrator":
                entry["admins"] += 1
    for site in sorted(sites):
        entry = sites[site]
        if entry["admins"] == 0:
            findings.append(Finding(
                site, "site-no-admin", "error",
                "site has %d users but no administrator, so "
                "nobody can manage it" % len(entry["users"])))
        elif entry["admins"] > max_admins:
            findings.append(Finding(
                site, "site-too-many-admins", "warning",
                "site has %d administrators, above the limit "
                "of %d, so admin access should be trimmed"
                % (entry["admins"], max_admins)))
    return findings


def summarize(users, findings):
    """Return the summary counts and the per-site and per-role tables."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    super_admins = sum(1 for user in users if user["super_admin"])
    no_role = sum(1 for user in users
                  if not user["sites"] and not user["super_admin"])
    never_logged_in = sum(1 for user in users
                          if user["last_login"] is None
                          and user["last_login_raw"] == "")
    duplicate_emails = sum(
        1 for item in findings if item.rule == "duplicate-email")
    site_map = {}
    role_map = {}
    for user in users:
        seen_roles = set()
        for site, role in user["sites"]:
            entry = site_map.setdefault(site, {
                "site": site, "users": set(), "admins": 0,
                "roles": set()})
            entry["users"].add(user["username"].lower())
            entry["roles"].add(role)
            if role == "administrator":
                entry["admins"] += 1
            role_entry = role_map.setdefault(role, {
                "role": role, "assignments": 0, "users": set()})
            role_entry["assignments"] += 1
            role_entry["users"].add(user["username"].lower())
            seen_roles.add(role)
    per_site = []
    for entry in sorted(site_map.values(), key=lambda item: item["site"]):
        per_site.append({"site": entry["site"],
                         "users": len(entry["users"]),
                         "admins": entry["admins"],
                         "roles": len(entry["roles"])})
    per_role = []
    for entry in sorted(role_map.values(), key=lambda item: item["role"]):
        per_role.append({"role": entry["role"],
                         "assignments": entry["assignments"],
                         "users": len(entry["users"])})
    return {"users": len(users),
            "sites": len(site_map),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "super_admins": super_admins,
            "no_role": no_role,
            "never_logged_in": never_logged_in,
            "duplicate_emails": duplicate_emails,
            "per_site": per_site,
            "per_role": per_role}


def render_text(users, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Users: %(users)d, sites: %(sites)d, findings: "
                 "%(findings)d, errors: %(errors)d, warnings: "
                 "%(warnings)d" % summary)
    lines.append("Super admins: %(super_admins)d, accounts with no "
                 "role: %(no_role)d, never logged in: "
                 "%(never_logged_in)d, duplicate emails: "
                 "%(duplicate_emails)d" % summary)
    lines.append("")
    lines.append("Per-site summary:")
    lines.append("%-12s %6s %6s %6s"
                 % ("site", "users", "admins", "roles"))
    for entry in summary["per_site"]:
        lines.append("%-12s %6d %6d %6d"
                     % (entry["site"], entry["users"],
                        entry["admins"], entry["roles"]))
    lines.append("")
    lines.append("Per-role summary:")
    lines.append("%-13s %11s %6s"
                 % ("role", "assignments", "users"))
    for entry in summary["per_role"]:
        lines.append("%-13s %11d %6d"
                     % (entry["role"], entry["assignments"],
                        entry["users"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All network accounts clean.")
    return "\n".join(lines) + "\n"


def render_json(users, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def parse_as_of(text):
    """Parse an --as-of date into an aware datetime, or None."""
    if text is None:
        return datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="wp-multisite-doctor",
        description="Audit a WordPress multisite users CSV "
                    "export for role-less accounts, admin sprawl, "
                    "and sites with no administrator.")
    parser.add_argument("csv_file",
                        help="multisite users CSV to audit")
    parser.add_argument("--stale-days", type=int,
                        default=DEFAULT_STALE_DAYS,
                        help="a last login older than this many "
                        "days is flagged as stale (default: 180)")
    parser.add_argument("--max-admins", type=int,
                        default=DEFAULT_MAX_ADMINS,
                        help="a site with more administrators than "
                        "this is flagged (default: 3)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare logins against, for "
                        "example 2026-11-18 (default: now)")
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
    if args.stale_days < 0:
        print("error: --stale-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.max_admins < 0:
        print("error: --max-admins must be at least 0",
              file=sys.stderr)
        return 2
    as_of = parse_as_of(args.as_of)
    if as_of is None:
        print("error: --as-of %r is not a readable date"
              % args.as_of, file=sys.stderr)
        return 2
    try:
        users, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(users, as_of,
                          stale_days=args.stale_days,
                          max_admins=args.max_admins))
    summary = summarize(users, findings)
    if args.json:
        report = render_json(users, findings, summary)
    else:
        report = render_text(users, findings, summary)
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
