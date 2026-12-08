"""WordPress posts audit CLI.

Reads a WordPress posts CSV export (one row per post: post id,
title, slug, status, published date, last modified date, word
count, category, featured image flag, excerpt flag, views) and
audits it for the content decay that quietly drains a blog's
search traffic: published posts not updated in a long time,
thin posts under a word threshold, posts with no featured
image, no excerpt, or no category, duplicate titles or slugs,
stale drafts older than the same threshold, posts whose
last-modified date is before their publish date, and bad data
such as malformed rows, invalid dates, and invalid word counts
or view counts, plus a refresh priority table ranked by age
and traffic.

Updating old posts is one of the highest return chores in
content work. HubSpot's historical optimization program found
that updating and republishing old posts lifted monthly organic
search views by an average of 106 percent, and 76 percent of
its monthly blog views and 92 percent of its leads came from
old posts. Semrush content audit data shows 82 percent of
high-ranking posts start losing traffic within 12 to 24 months
without maintenance. SEO plugins audit meta live inside
WordPress, so this tool audits the posts export offline,
before the next content sprint, and ranks what to refresh
first.

Each problem is a finding with a post id, a rule name, a
severity (error or warning), and a message. Errors are decay,
duplicates, or badly recorded data; warnings are patterns
worth investigating. --check exits 1 when any error is found,
and --strict also fails on warnings.

Dates are parsed defensively. A bad date is reported as a
finding and the row is still audited on the fields that did
parse, so one bad row never crashes the run.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 wp_post_doctor.py examples/posts.csv
    python3 wp_post_doctor.py posts.csv --json --check
    python3 wp_post_doctor.py posts.csv --as-of 2026-11-18
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_STALE_DAYS = 365
DEFAULT_MIN_WORDS = 300

KNOWN_STATUSES = (
    "published", "draft", "pending", "private", "trash",
    "scheduled", "future",
)
# Statuses that take part in the content checks. Only a
# published post can be stale, thin, or missing a featured
# image, excerpt, or category. A draft is checked only for
# going stale, and every status is checked for duplicates
# and bad dates.
PUBLISHED_STATUSES = ("published",)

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
    """One audit finding for one post."""

    def __init__(self, post, rule, severity, message):
        self.post = post
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"post": self.post, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.post, self.message)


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
    valid state for word count and views. A value that is not
    a whole number, or a negative number, is invalid.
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


def parse_flag(text):
    """Parse a yes/no flag field into True or False.

    An empty field, or one of the no values, means False. A yes
    value, a URL, or any other non-empty value means True: a
    featured image column often holds the image URL itself,
    and an excerpt column often holds the excerpt text, so a
    non-empty value in either column means the thing exists.
    """
    if text is None:
        return False
    text = text.strip()
    if text.lower() in FALSE_VALUES:
        return False
    return True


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


def normalize_title(title):
    """Normalize a title for duplicate detection."""
    return " ".join(title.strip().casefold().split())


def normalize_slug(slug):
    """Normalize a slug for duplicate detection."""
    return slug.strip().casefold()


def truncate(text, width):
    """Shorten text to width characters, with an ellipsis."""
    if len(text) <= width:
        return text
    return text[:width - 3] + "..."


def parse_csv(path, as_of):
    """Parse a WordPress posts CSV export.

    Returns (posts, findings). Each post is a dict with the
    id, title, slug, status, the parsed published and last
    modified dates, word count, category, featured image and
    excerpt flags, and views. Rows with the wrong number of
    fields are reported as malformed-row errors and skipped,
    never a crash. A UTF-8 BOM header is handled. Extra
    columns are ignored.
    """
    findings = []
    posts = []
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
        id_column = find_column(header, ("post_id", "post", "id"))
        if id_column is None:
            raise ValueError(
                "%s has no post_id column (header is: %s)"
                % (path, ", ".join(header)))
        title_column = find_column(header, ("title", "post_title"))
        slug_column = find_column(header, ("slug", "post_name",
                                           "post_slug"))
        status_column = find_column(header, ("status", "post_status"))
        published_column = find_column(
            header, ("published_date", "published", "date",
                     "published_at", "post_date"))
        modified_column = find_column(
            header, ("last_modified_date", "modified",
                     "last_modified", "updated", "modified_date",
                     "post_modified"))
        words_column = find_column(
            header, ("word_count", "words", "wordcount"))
        category_column = find_column(
            header, ("category", "categories", "category_name"))
        image_column = find_column(
            header, ("featured_image", "featured_image_url",
                     "has_featured_image", "image"))
        excerpt_column = find_column(
            header, ("excerpt", "has_excerpt", "post_excerpt"))
        views_column = find_column(header, ("views", "pageviews",
                                            "page_views"))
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
            post_id = cells[id_column] or "row %d" % line_number
            post = {"id": post_id,
                    "title": (cells[title_column]
                              if title_column else ""),
                    "slug": (cells[slug_column]
                             if slug_column else ""),
                    "status": (cells[status_column].lower()
                               if status_column
                               and cells[status_column] else ""),
                    "published_date": None,
                    "last_modified_date": None,
                    "word_count": None,
                    "category": (cells[category_column]
                                 if category_column else ""),
                    "featured_image": False,
                    "excerpt": False,
                    "views": None,
                    "word_count_invalid": False,
                    "views_invalid": False,
                    "line": line_number}
            for column, key, label in (
                    (published_column, "published_date",
                     "published_date"),
                    (modified_column, "last_modified_date",
                     "last_modified_date")):
                if column is None:
                    continue
                raw = cells[column]
                if not raw:
                    continue
                parsed = parse_date(raw)
                if parsed is None:
                    findings.append(Finding(
                        post_id, "invalid-date", "error",
                        "%s %r is not a readable date"
                        % (label, raw)))
                else:
                    post[key] = parsed
            if words_column is not None:
                words, valid = parse_int(cells[words_column])
                if not valid:
                    post["word_count_invalid"] = True
                    findings.append(Finding(
                        post_id, "invalid-word-count", "error",
                        "word_count %r is not a valid "
                        "non-negative whole number, so the thin "
                        "post check was skipped for this post"
                        % cells[words_column]))
                else:
                    post["word_count"] = words
            if views_column is not None:
                views, valid = parse_int(cells[views_column])
                if not valid:
                    post["views_invalid"] = True
                    findings.append(Finding(
                        post_id, "invalid-views", "error",
                        "views %r is not a valid non-negative "
                        "whole number, so it was left out of the "
                        "views total" % cells[views_column]))
                else:
                    post["views"] = views
            if image_column is not None:
                post["featured_image"] = parse_flag(
                    cells[image_column])
            if excerpt_column is not None:
                post["excerpt"] = parse_flag(cells[excerpt_column])
            posts.append(post)
    return posts, findings


def audit(posts, as_of, stale_days=DEFAULT_STALE_DAYS,
          min_words=DEFAULT_MIN_WORDS):
    """Audit a parsed post list and return a list of findings."""
    findings = []
    for post in posts:
        post_id = post["id"]
        status = post["status"]
        published = post["published_date"]
        modified = post["last_modified_date"]
        if not post["title"]:
            findings.append(Finding(
                post_id, "missing-title", "error",
                "post has no title, so it cannot be found by "
                "its title or checked for duplicate titles"))
        if not post["slug"]:
            findings.append(Finding(
                post_id, "missing-slug", "warning",
                "post has no slug, so WordPress will generate "
                "one from the title and the URL may change"))
        if status and status not in KNOWN_STATUSES:
            findings.append(Finding(
                post_id, "unknown-status", "warning",
                "status %r is not a known status "
                "(published, draft, pending, private, trash, "
                "scheduled, future), so the post was treated "
                "as not published" % status))
        if status in PUBLISHED_STATUSES \
                and published is not None \
                and modified is not None and modified < published:
            findings.append(Finding(
                post_id, "modified-before-published", "error",
                "last_modified_date %s is before "
                "published_date %s, so one of the two dates "
                "is wrong"
                % (modified.strftime("%Y-%m-%d"),
                   published.strftime("%Y-%m-%d"))))
        if status in PUBLISHED_STATUSES:
            if modified is not None:
                age = days_between(modified, as_of)
                if age > stale_days:
                    findings.append(Finding(
                        post_id, "stale-post", "error",
                        "last updated %s, %s days ago, more "
                        "than the %d day stale threshold, so "
                        "the post is due a refresh"
                        % (modified.strftime("%Y-%m-%d"),
                           fmt_days(age), stale_days)))
            if post["word_count"] is None \
                    and not post["word_count_invalid"]:
                findings.append(Finding(
                    post_id, "missing-word-count", "warning",
                    "post has no word count recorded, so the "
                    "thin post check was skipped for this post"))
            elif post["word_count"] is not None \
                    and post["word_count"] < min_words:
                findings.append(Finding(
                    post_id, "thin-post", "error",
                    "post has only %d words, below the minimum "
                    "of %d, so it is too thin to rank well"
                    % (post["word_count"], min_words)))
            if not post["featured_image"]:
                findings.append(Finding(
                    post_id, "no-featured-image", "warning",
                    "post has no featured image, so it shows "
                    "no thumbnail in archives and social "
                    "shares"))
            if not post["excerpt"]:
                findings.append(Finding(
                    post_id, "no-excerpt", "warning",
                    "post has no excerpt, so archive pages "
                    "fall back to a cut-off first paragraph"))
            if not post["category"]:
                findings.append(Finding(
                    post_id, "no-category", "warning",
                    "post has no category, so readers cannot "
                    "find it by browsing the blog"))
        elif status == "draft":
            last_touched = modified if modified is not None \
                else published
            if last_touched is not None:
                age = days_between(last_touched, as_of)
                if age > stale_days:
                    findings.append(Finding(
                        post_id, "stale-draft", "warning",
                        "draft last touched %s, %s days ago, "
                        "more than the %d day stale threshold, "
                        "so finish it or delete it"
                        % (last_touched.strftime("%Y-%m-%d"),
                           fmt_days(age), stale_days)))
    findings.extend(check_duplicates(posts))
    return findings


def check_duplicates(posts):
    """Flag duplicate titles and duplicate slugs.

    Titles are compared case-insensitively with collapsed
    whitespace, slugs case-insensitively. Each duplicate is
    reported once, on the later row, so the report reads in
    export order.
    """
    findings = []
    for key, label, rule in (
            ("title", "title", "duplicate-title"),
            ("slug", "slug", "duplicate-slug")):
        seen = {}
        for post in posts:
            value = post[key]
            if not value:
                continue
            if key == "title":
                normalized = normalize_title(value)
            else:
                normalized = normalize_slug(value)
            if normalized in seen:
                findings.append(Finding(
                    post["id"], rule, "error",
                    "%s %r is already used by post %s, so "
                    "the two posts compete for the same "
                    "search result" % (label, value,
                                       seen[normalized])))
            else:
                seen[normalized] = post["id"]
    return findings


def refresh_priority(posts, findings, as_of):
    """Return the refresh priority rows.

    Published posts with at least one finding and a parseable
    last modified date, ranked by days since update, then by
    views, both highest first: the oldest high-traffic post is
    the one to refresh first.
    """
    counts = {}
    for item in findings:
        counts[item.post] = counts.get(item.post, 0) + 1
    rows = []
    for post in posts:
        if post["status"] not in PUBLISHED_STATUSES:
            continue
        if post["id"] not in counts:
            continue
        if post["last_modified_date"] is None:
            continue
        rows.append({
            "post": post["id"],
            "title": post["title"],
            "days_since_update": days_between(
                post["last_modified_date"], as_of),
            "views": post["views"] if post["views"] is not None
                     else 0,
            "findings": counts[post["id"]]})
    rows.sort(key=lambda item: (-item["days_since_update"],
                                -item["views"], item["post"]))
    return rows


def oldest_published_post(posts, as_of):
    """Return the published post longest without an update, or None."""
    oldest = None
    for post in posts:
        if post["status"] not in PUBLISHED_STATUSES:
            continue
        if post["last_modified_date"] is None:
            continue
        days = days_between(post["last_modified_date"], as_of)
        views = post["views"] if post["views"] is not None else 0
        key = (-days, -views, post["id"])
        if oldest is None or key < oldest[0]:
            oldest = (key, {
                "post": post["id"],
                "title": post["title"],
                "days_since_update": days,
            })
    return oldest[1] if oldest is not None else None


def summarize(posts, findings, as_of):
    """Return the summary counts for a post list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    total_views = sum(
        post["views"] for post in posts
        if post["views"] is not None)
    total_words = sum(
        post["word_count"] for post in posts
        if post["word_count"] is not None)
    return {"posts": len(posts),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "published": sum(
                1 for post in posts
                if post["status"] in PUBLISHED_STATUSES),
            "drafts": sum(
                1 for post in posts if post["status"] == "draft"),
            "stale_posts": sum(
                1 for item in findings
                if item.rule == "stale-post"),
            "thin_posts": sum(
                1 for item in findings
                if item.rule == "thin-post"),
            "duplicate_titles": sum(
                1 for item in findings
                if item.rule == "duplicate-title"),
            "duplicate_slugs": sum(
                1 for item in findings
                if item.rule == "duplicate-slug"),
            "total_views": total_views,
            "total_words": total_words,
            "refresh_priority": refresh_priority(
                posts, findings, as_of),
            "oldest_published": oldest_published_post(posts, as_of)}


def render_text(posts, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Posts: %(posts)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Published: %(published)d, drafts: %(drafts)d, "
                 "stale posts: %(stale_posts)d, thin posts: "
                 "%(thin_posts)d, duplicate titles: "
                 "%(duplicate_titles)d, duplicate slugs: "
                 "%(duplicate_slugs)d" % summary)
    lines.append("Total views: %(total_views)s, total words: "
                 "%(total_words)s"
                 % {"total_views": format(summary["total_views"], ",d"),
                    "total_words": format(summary["total_words"], ",d")})
    oldest = summary.get("oldest_published")
    if oldest is not None:
        lines.append("Oldest published post: %s (%s), %s days "
                     "since update"
                     % (oldest["post"], oldest["title"],
                        fmt_days(oldest["days_since_update"])))
    lines.append("")
    lines.append("Refresh priority:")
    lines.append("%-8s %-40s %12s %10s %8s"
                 % ("post", "title", "days stale", "views",
                    "findings"))
    for row in summary["refresh_priority"]:
        lines.append("%-8s %-40s %12s %10s %8d"
                     % (row["post"],
                        truncate(row["title"], 40),
                        fmt_days(row["days_since_update"]),
                        format(row["views"], ",d"),
                        row["findings"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All posts clean.")
    return "\n".join(lines) + "\n"


def render_json(posts, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report.pop("oldest_published", None)
    priority = []
    for row in summary["refresh_priority"]:
        priority.append({
            "post": row["post"],
            "title": row["title"],
            "days_since_update": round(
                row["days_since_update"], 1),
            "views": row["views"],
            "findings": row["findings"]})
    report["refresh_priority"] = priority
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
        prog="wp-post-doctor",
        description="Audit a WordPress posts CSV export for "
                    "stale and thin posts, missing featured "
                    "images, excerpts, and categories, duplicate "
                    "titles and slugs, and stale drafts.")
    parser.add_argument("csv_file",
                        help="WordPress posts CSV to audit")
    parser.add_argument("--stale-days", type=parse_int_arg,
                        default=DEFAULT_STALE_DAYS,
                        help="a published post not updated in "
                        "more than this many days is flagged "
                        "as stale (default: 365)")
    parser.add_argument("--min-words", type=parse_int_arg,
                        default=DEFAULT_MIN_WORDS,
                        help="a published post with fewer words "
                        "than this is flagged as thin "
                        "(default: 300)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare last modified "
                        "dates against, for example 2026-11-18 "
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
    try:
        posts, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(posts, as_of,
                          stale_days=args.stale_days,
                          min_words=args.min_words))
    summary = summarize(posts, findings, as_of)
    if args.json:
        report = render_json(posts, findings, summary)
    else:
        report = render_text(posts, findings, summary)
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
