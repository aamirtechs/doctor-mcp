"""WordPress post revisions audit CLI.

Reads a WordPress post revisions CSV export (one row per post:
post id, title, status, revision count, autosave count, oldest
and newest revision dates, revision authors, last editor, and
optionally word count or content length) and audits it for the
revision bloat that quietly inflates wp_posts: posts carrying
more revisions than a retention cap, revisions older than a
retention window, posts whose revisions outnumber their
published content by a wide ratio, revisions authored by
deleted or unknown users, autosave-only bloat on drafts,
posts with revisions but no published version, and bad data
such as malformed rows, invalid dates, and invalid counts,
plus a per-post bloat table ranked by revision count.

WordPress keeps unlimited revisions by default, so a page
edited weekly for three years carries 150 plus old copies of
itself in wp_posts, and revision counts in the tens of
thousands are common on older content sites. Nobody notices
until a migration or a backup starts crawling. Guides flag
revisions outnumbering published posts by more than 3 to 1 as
a clear sign of trouble. Cleanup plugins delete revisions
live inside WordPress, so this tool audits the revisions
export offline, before anything is deleted, and ranks which
posts are the bloat.

Each problem is a finding with a post id, a rule name, a
severity (error or warning), and a message. Errors are bloat,
orphaned revisions, or badly recorded data; warnings are
patterns worth investigating. --check exits 1 when any error
is found, and --strict also fails on warnings.

Dates are parsed defensively. A bad date is reported as a
finding and the row is still audited on the fields that did
parse, so one bad row never crashes the run.

The revision-to-content ratio needs a word count or a content
length column. When a word count is present, the ratio is
revisions per 100 words. When only a content length in
characters is present, the word count is estimated as
characters divided by 5, the usual rough average for an
English word plus its following space. When neither column
exists, the ratio falls back to a proxy: revisions per
published version, and each post has exactly one published
version, so the ratio is simply the revision count. That
proxy is deliberately strict, so a post with more than
--ratio-limit revisions is flagged, and the finding message
says the proxy was used. Exporting a word count column gives
the real ratio.

Zero dependencies, Python 3.9 or newer, standard library only.

Usage:
    python3 wp_revision_doctor.py examples/revisions.csv
    python3 wp_revision_doctor.py revisions.csv --json --check
    python3 wp_revision_doctor.py revisions.csv --as-of 2026-12-03
"""

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_MAX_REVISIONS = 10
DEFAULT_RETENTION_DAYS = 365
DEFAULT_RATIO_LIMIT = 3.0

KNOWN_STATUSES = (
    "published", "draft", "pending", "private", "trash",
    "scheduled", "future",
)
# Statuses that take part in the content checks. Only a
# published post can have a revision-to-content ratio, since
# the ratio measures revisions against published content.
PUBLISHED_STATUSES = ("published",)
# Statuses with no published version: real revisions on one
# of these posts are work with nothing live to show for it.
NO_PUBLISHED_VERSION_STATUSES = ("draft", "pending", "trash")
# Statuses where autosave-only revisions are bloat rather
# than work in progress.
AUTOSAVE_BLOAT_STATUSES = ("draft", "pending")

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

# Author entries that mean the user behind the revision no
# longer exists in WordPress: the account was deleted, the
# export recorded no name, or the revision was made by a
# guest or an anonymous account. Single words are matched on
# word boundaries, so a display name like "guesthouse" does
# not match, while phrases are matched as substrings, so
# "(deleted user)" and "Deleted User" both match. A real
# display name never contains these words, so a match is a
# genuine unknown author.
UNKNOWN_AUTHOR_MARKERS = (
    "deleted", "unknown", "removed", "former user",
    "user 0", "id 0", "anonymous", "guest",
)

# Rough average length of an English word plus its following
# space, used only to estimate a word count from a content
# length in characters when no word count column exists.
CHARS_PER_WORD = 5.0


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
    valid state for counts that were not exported. A value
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


def split_authors(text):
    """Split a revision authors field into one name per entry.

    Authors are separated by semicolons or pipes. Commas are
    not separators, because a display name can hold one.
    Empty entries are dropped, so a trailing separator does
    not create a phantom author.
    """
    if text is None:
        return []
    entries = []
    for part in text.replace("|", ";").split(";"):
        entry = part.strip()
        if entry:
            entries.append(entry)
    return entries


def is_unknown_author(entry):
    """Return True when an author entry marks a deleted or
    unknown user."""
    lowered = entry.strip().casefold()
    for marker in UNKNOWN_AUTHOR_MARKERS:
        if " " in marker:
            if marker in lowered:
                return True
        elif re.search(r"\b%s\b" % re.escape(marker), lowered):
            return True
    return False


def ratio_for(post, ratio_source):
    """Return the revision-to-content ratio for a post.

    Returns (ratio, words) where words is the word count the
    ratio was computed from, or (None, None) when the ratio
    cannot be computed for this post. The ratio is revisions
    per 100 words when a word count or a content length is
    available, and revisions per published version (one
    published version per post, so just the revision count)
    when neither column exists. A word count of zero with
    revisions present gives an infinite ratio.
    """
    revisions = post["revision_count"]
    if revisions is None:
        return None, None
    if ratio_source == "word_count":
        words = post["word_count"]
        if words is None:
            return None, None
        if words == 0:
            if revisions == 0:
                return 0.0, 0
            return float("inf"), 0
        return revisions / (words / 100.0), words
    if ratio_source == "content_length":
        length = post["content_length"]
        if length is None:
            return None, None
        words = length / CHARS_PER_WORD
        if words == 0:
            if revisions == 0:
                return 0.0, 0
            return float("inf"), 0
        return revisions / (words / 100.0), int(words)
    # Proxy: no word count or content length column, so the
    # ratio is revisions per published version.
    return float(revisions), None


def fmt_ratio(ratio):
    """Format a ratio for display, or '-' when not applicable."""
    if ratio is None:
        return "-"
    if ratio == float("inf"):
        return "inf"
    return "%.2f" % ratio


def parse_csv(path, as_of):
    """Parse a WordPress post revisions CSV export.

    Returns (posts, findings, ratio_source). Each post is a
    dict with the id, title, status, revision and autosave
    counts, the parsed oldest and newest revision dates, the
    revision authors and last editor, and the word count or
    content length when present. ratio_source is "word_count",
    "content_length", or "proxy" for the no-column fallback.
    Rows with the wrong number of fields are reported as
    malformed-row errors and skipped, never a crash. A UTF-8
    BOM header is handled. Extra columns are ignored.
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
        status_column = find_column(header, ("status", "post_status"))
        revisions_column = find_column(
            header, ("revision_count", "revisions",
                     "revision-count", "total_revisions"))
        autosaves_column = find_column(
            header, ("autosave_count", "autosaves",
                     "autosave-count"))
        oldest_column = find_column(
            header, ("oldest_revision_date", "oldest_revision",
                     "first_revision_date", "oldest_revision_at"))
        newest_column = find_column(
            header, ("newest_revision_date", "newest_revision",
                     "last_revision_date", "newest_revision_at"))
        authors_column = find_column(
            header, ("revision_authors", "authors",
                     "revision_authors_list", "authors_list"))
        editor_column = find_column(
            header, ("last_editor", "editor", "last_modified_by"))
        words_column = find_column(
            header, ("word_count", "words", "wordcount"))
        length_column = find_column(
            header, ("content_length", "content_chars",
                     "characters", "length"))
        if words_column is not None:
            ratio_source = "word_count"
        elif length_column is not None:
            ratio_source = "content_length"
        else:
            ratio_source = "proxy"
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
                    "status": (cells[status_column].lower()
                               if status_column
                               and cells[status_column] else ""),
                    "revision_count": None,
                    "autosave_count": 0,
                    "oldest_revision_date": None,
                    "newest_revision_date": None,
                    "revision_authors": (
                        cells[authors_column]
                        if authors_column else ""),
                    "last_editor": (
                        cells[editor_column]
                        if editor_column else ""),
                    "word_count": None,
                    "content_length": None,
                    "revision_count_invalid": False,
                    "autosave_count_invalid": False,
                    "word_count_invalid": False,
                    "content_length_invalid": False,
                    "oldest_date_invalid": False,
                    "newest_date_invalid": False,
                    "line": line_number}
            for column, key, label, invalid_key in (
                    (oldest_column, "oldest_revision_date",
                     "oldest_revision_date", "oldest_date_invalid"),
                    (newest_column, "newest_revision_date",
                     "newest_revision_date", "newest_date_invalid")):
                if column is None:
                    continue
                raw = cells[column]
                if not raw:
                    continue
                parsed = parse_date(raw)
                if parsed is None:
                    post[invalid_key] = True
                    findings.append(Finding(
                        post_id, "invalid-date", "error",
                        "%s %r is not a readable date"
                        % (label, raw)))
                else:
                    post[key] = parsed
            if revisions_column is not None:
                count, valid = parse_int(cells[revisions_column])
                if not valid:
                    post["revision_count_invalid"] = True
                    findings.append(Finding(
                        post_id, "invalid-revision-count", "error",
                        "revision_count %r is not a valid "
                        "non-negative whole number, so the "
                        "revision count checks were skipped "
                        "for this post"
                        % cells[revisions_column]))
                else:
                    post["revision_count"] = count
            if autosaves_column is not None:
                count, valid = parse_int(cells[autosaves_column])
                if not valid:
                    post["autosave_count_invalid"] = True
                    findings.append(Finding(
                        post_id, "invalid-autosave-count", "error",
                        "autosave_count %r is not a valid "
                        "non-negative whole number, so the "
                        "autosave checks were skipped for "
                        "this post"
                        % cells[autosaves_column]))
                elif count is not None:
                    post["autosave_count"] = count
            if words_column is not None:
                words, valid = parse_int(cells[words_column])
                if not valid:
                    post["word_count_invalid"] = True
                    findings.append(Finding(
                        post_id, "invalid-word-count", "error",
                        "word_count %r is not a valid "
                        "non-negative whole number, so the "
                        "ratio check was skipped for this post"
                        % cells[words_column]))
                else:
                    post["word_count"] = words
            if length_column is not None:
                length, valid = parse_int(cells[length_column])
                if not valid:
                    post["content_length_invalid"] = True
                    findings.append(Finding(
                        post_id, "invalid-content-length", "error",
                        "content_length %r is not a valid "
                        "non-negative whole number, so the "
                        "ratio check was skipped for this post"
                        % cells[length_column]))
                else:
                    post["content_length"] = length
            posts.append(post)
    return posts, findings, ratio_source


def audit(posts, as_of, ratio_source,
          max_revisions=DEFAULT_MAX_REVISIONS,
          retention_days=DEFAULT_RETENTION_DAYS,
          ratio_limit=DEFAULT_RATIO_LIMIT):
    """Audit a parsed post list and return a list of findings."""
    findings = []
    for post in posts:
        post_id = post["id"]
        status = post["status"]
        revisions = post["revision_count"]
        autosaves = post["autosave_count"]
        oldest = post["oldest_revision_date"]
        newest = post["newest_revision_date"]
        if not post["title"]:
            findings.append(Finding(
                post_id, "missing-title", "error",
                "post has no title, so it cannot be found by "
                "its title in the bloat table"))
        if status and status not in KNOWN_STATUSES:
            findings.append(Finding(
                post_id, "unknown-status", "warning",
                "status %r is not a known status "
                "(published, draft, pending, private, trash, "
                "scheduled, future), so the post was treated "
                "as not published" % status))
        if post["revision_count_invalid"]:
            # Count-based checks are skipped for this post, but
            # the date checks below still run on what parsed.
            pass
        elif revisions is not None and revisions > max_revisions:
            findings.append(Finding(
                post_id, "too-many-revisions", "error",
                "post has %d revisions, more than the cap of "
                "%d, so old copies should be pruned"
                % (revisions, max_revisions)))
        if oldest is not None:
            age = days_between(oldest, as_of)
            if age > retention_days:
                findings.append(Finding(
                    post_id, "stale-revisions", "error",
                    "oldest revision is from %s, %s days ago, "
                    "more than the %d day retention window, "
                    "so revisions that old should be pruned"
                    % (oldest.strftime("%Y-%m-%d"),
                       fmt_days(age), retention_days)))
        if oldest is not None and newest is not None \
                and newest < oldest:
            findings.append(Finding(
                post_id, "newest-before-oldest", "error",
                "newest_revision_date %s is before "
                "oldest_revision_date %s, so one of the two "
                "dates is wrong"
                % (newest.strftime("%Y-%m-%d"),
                   oldest.strftime("%Y-%m-%d"))))
        if revisions is not None and revisions > 0:
            if oldest is None and not post["oldest_date_invalid"]:
                findings.append(Finding(
                    post_id, "missing-revision-date", "warning",
                    "post has %d revisions but no oldest "
                    "revision date, so the retention check "
                    "was skipped for this post" % revisions))
            if newest is None and not post["newest_date_invalid"]:
                findings.append(Finding(
                    post_id, "missing-revision-date", "warning",
                    "post has %d revisions but no newest "
                    "revision date" % revisions))
        if not post["autosave_count_invalid"] \
                and revisions is not None \
                and autosaves > revisions:
            findings.append(Finding(
                post_id, "autosave-exceeds-revisions", "error",
                "post has %d autosaves but only %d revisions, "
                "so one of the two counts is wrong"
                % (autosaves, revisions)))
        if status in PUBLISHED_STATUSES:
            ratio, words = ratio_for(post, ratio_source)
            if ratio is not None and ratio > ratio_limit:
                if ratio_source == "proxy":
                    detail = ("no word count or content length "
                              "column was exported, so the ratio "
                              "is revisions per published "
                              "version")
                elif ratio_source == "content_length":
                    detail = ("about %d words estimated from "
                              "the content length" % words)
                else:
                    detail = "%d words" % words
                findings.append(Finding(
                    post_id, "high-revision-ratio", "error",
                    "post has %s revisions per 100 words, "
                    "above the limit of %.2f (%s), so the "
                    "post is edited far more than its size "
                    "justifies"
                    % (fmt_ratio(ratio), ratio_limit, detail)))
            if ratio_source == "word_count" \
                    and post["word_count"] is None \
                    and not post["word_count_invalid"]:
                findings.append(Finding(
                    post_id, "missing-word-count", "warning",
                    "post has no word count recorded, so the "
                    "ratio check was skipped for this post"))
            elif ratio_source == "content_length" \
                    and post["content_length"] is None \
                    and not post["content_length_invalid"]:
                findings.append(Finding(
                    post_id, "missing-content-length", "warning",
                    "post has no content length recorded, so "
                    "the ratio check was skipped for this "
                    "post"))
        if status in AUTOSAVE_BLOAT_STATUSES \
                and not post["autosave_count_invalid"] \
                and revisions is not None \
                and autosaves > 0 and revisions == autosaves:
            findings.append(Finding(
                post_id, "autosave-bloat", "warning",
                "draft has %d revisions and every one is an "
                "autosave, so the post is autosave bloat "
                "with no real edit saved"
                % revisions))
        if status in NO_PUBLISHED_VERSION_STATUSES \
                and revisions is not None \
                and not post["autosave_count_invalid"] \
                and revisions > autosaves:
            findings.append(Finding(
                post_id, "revisions-no-published-version", "error",
                "post has %d real revisions but no published "
                "version, so the work exists only as old "
                "copies; publish it or delete it"
                % (revisions - autosaves)))
        authors = split_authors(post["revision_authors"])
        unknown = [entry for entry in authors
                   if is_unknown_author(entry)]
        for entry in unknown:
            findings.append(Finding(
                post_id, "unknown-revision-author", "error",
                "revision author %r is a deleted or unknown "
                "user, so those revisions cannot be traced "
                "to anyone" % entry))
        if revisions is not None and revisions > 0:
            if not authors:
                findings.append(Finding(
                    post_id, "missing-revision-authors", "warning",
                    "post has %d revisions but no revision "
                    "authors recorded, so the authors cannot "
                    "be checked" % revisions))
            if not post["last_editor"]:
                findings.append(Finding(
                    post_id, "missing-last-editor", "warning",
                    "post has %d revisions but no last editor "
                    "recorded, so the last edit cannot be "
                    "traced to anyone" % revisions))
            elif is_unknown_author(post["last_editor"]):
                findings.append(Finding(
                    post_id, "unknown-revision-author", "error",
                    "last editor %r is a deleted or unknown "
                    "user, so the last edit cannot be traced "
                    "to anyone" % post["last_editor"]))
    return findings


def bloat_table(posts, findings, ratio_source):
    """Return the per-post revision bloat table rows.

    Posts with at least one finding and a known revision
    count, ranked by revision count highest first, then by
    finding count highest first, then by post id. Each row
    carries the post id, title, revision and autosave counts,
    the estimated wp_posts rows (one row per revision plus
    the post itself), the oldest revision date, the ratio,
    and the finding count.
    """
    counts = {}
    for item in findings:
        counts[item.post] = counts.get(item.post, 0) + 1
    rows = []
    for post in posts:
        if post["id"] not in counts:
            continue
        if post["revision_count"] is None:
            continue
        ratio, _words = ratio_for(post, ratio_source)
        if post["status"] not in PUBLISHED_STATUSES:
            ratio = None
        rows.append({
            "post": post["id"],
            "title": post["title"],
            "revisions": post["revision_count"],
            "autosaves": post["autosave_count"],
            "est_rows": post["revision_count"] + 1,
            "oldest": (post["oldest_revision_date"]
                       .strftime("%Y-%m-%d")
                       if post["oldest_revision_date"] is not None
                       else "-"),
            "ratio": fmt_ratio(ratio),
            "findings": counts[post["id"]]})
    rows.sort(key=lambda item: (-item["revisions"],
                                -item["findings"], item["post"]))
    return rows


def summarize(posts, findings, as_of, ratio_source):
    """Return the summary counts for a post list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    total_revisions = sum(
        post["revision_count"] for post in posts
        if post["revision_count"] is not None)
    total_autosaves = sum(
        post["autosave_count"] for post in posts
        if not post["autosave_count_invalid"])
    return {"posts": len(posts),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "published": sum(
                1 for post in posts
                if post["status"] in PUBLISHED_STATUSES),
            "drafts": sum(
                1 for post in posts if post["status"] == "draft"),
            "total_revisions": total_revisions,
            "total_autosaves": total_autosaves,
            "over_cap": sum(
                1 for item in findings
                if item.rule == "too-many-revisions"),
            "stale_revisions": sum(
                1 for item in findings
                if item.rule == "stale-revisions"),
            "high_ratio": sum(
                1 for item in findings
                if item.rule == "high-revision-ratio"),
            "unknown_authors": sum(
                1 for item in findings
                if item.rule == "unknown-revision-author"),
            "autosave_bloat": sum(
                1 for item in findings
                if item.rule == "autosave-bloat"),
            "no_published_version": sum(
                1 for item in findings
                if item.rule == "revisions-no-published-version"),
            "bloat_table": bloat_table(
                posts, findings, ratio_source)}


def render_text(posts, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Posts: %(posts)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Published: %(published)d, drafts: %(drafts)d, "
                 "total revisions: %(total_revisions)s, total "
                 "autosaves: %(total_autosaves)s"
                 % {"published": summary["published"],
                    "drafts": summary["drafts"],
                    "total_revisions": format(
                        summary["total_revisions"], ",d"),
                    "total_autosaves": format(
                        summary["total_autosaves"], ",d")})
    lines.append("Over cap: %(over_cap)d, stale revisions: "
                 "%(stale_revisions)d, high ratio: %(high_ratio)d, "
                 "unknown authors: %(unknown_authors)d, autosave "
                 "bloat: %(autosave_bloat)d, no published "
                 "version: %(no_published_version)d" % summary)
    lines.append("")
    lines.append("Revision bloat:")
    lines.append("%-8s %-38s %9s %9s %8s %12s %6s %8s"
                 % ("post", "title", "revisions", "autosaves",
                    "est rows", "oldest", "ratio", "findings"))
    for row in summary["bloat_table"]:
        lines.append("%-8s %-38s %9d %9d %8d %12s %6s %8d"
                     % (row["post"],
                        truncate(row["title"], 38),
                        row["revisions"],
                        row["autosaves"],
                        row["est_rows"],
                        row["oldest"],
                        row["ratio"],
                        row["findings"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All posts clean.")
    return "\n".join(lines) + "\n"


def truncate(text, width):
    """Shorten text to width characters, with an ellipsis."""
    if len(text) <= width:
        return text
    return text[:width - 3] + "..."


def render_json(posts, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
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


def parse_float_arg(text):
    """Parse a non-negative number CLI argument."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a valid number" % text)
    if value < 0:
        raise argparse.ArgumentTypeError(
            "value must be at least 0")
    return value


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="wp-revision-doctor",
        description="Audit a WordPress post revisions CSV "
                    "export for posts over a revision cap, "
                    "revisions older than a retention window, "
                    "high revision-to-content ratios, revisions "
                    "by deleted or unknown users, autosave-only "
                    "bloat on drafts, and posts with revisions "
                    "but no published version.")
    parser.add_argument("csv_file",
                        help="WordPress post revisions CSV to audit")
    parser.add_argument("--max-revisions", type=parse_int_arg,
                        default=DEFAULT_MAX_REVISIONS,
                        help="a post with more revisions than "
                        "this is flagged as over the cap "
                        "(default: 10)")
    parser.add_argument("--retention-days", type=parse_int_arg,
                        default=DEFAULT_RETENTION_DAYS,
                        help="revisions older than this many days "
                        "are flagged as stale (default: 365)")
    parser.add_argument("--ratio-limit", type=parse_float_arg,
                        default=DEFAULT_RATIO_LIMIT,
                        help="a published post with more revisions "
                        "per 100 words than this is flagged "
                        "(default: 3)")
    parser.add_argument("--as-of", default=None,
                        help="date to compare revision dates "
                        "against, for example 2026-12-03 "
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
        posts, findings, ratio_source = parse_csv(args.csv_file,
                                                  as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(posts, as_of, ratio_source,
                          max_revisions=args.max_revisions,
                          retention_days=args.retention_days,
                          ratio_limit=args.ratio_limit))
    summary = summarize(posts, findings, as_of, ratio_source)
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
