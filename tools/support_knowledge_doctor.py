"""Support knowledge base audit CLI.

Reads a help center article CSV export (from a
Zendesk, Intercom, or Freshdesk help center export, or
a support team's article spreadsheet) and audits
every article for the problems that quietly rot a
knowledge base: stale articles nobody updated in over
a year, articles with no views at all, articles with
no votes, and articles that were never updated since
they were created. It also prints a healthy count
(articles with no error findings), total views, and a
per-status table, so a support manager can see at a
glance which articles need a refresh and which ones
nobody reads.

A help center only deflects tickets when its articles
are current and findable. A stale article sends
customers down a wrong path, a zero-view article is a
page nobody ever finds, and an article with no votes
is one nobody bothered to rate, which usually means
nobody reads it either. Help centers show view counts
and vote counts, but nobody audits the export itself
to say which articles are stale, invisible, or
abandoned. This tool is that audit: it ranks the
articles in the export alone, and never touches a live
help center API.

Each problem is a finding with an article id, a rule
name, a severity (error or warning), and a message.
Errors are stale articles and data that cannot be
trusted; warnings are zero-view articles, articles
with no votes, articles never updated, and stale
drafts. --check exits 1 when any error is found, and
--strict also fails on warnings.

Dates are parsed defensively. A bad date or count is
reported as a finding and the row is still audited on
the fields that did parse, so one bad row never
crashes the run.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 support_knowledge_doctor.py examples/articles.csv
    python3 support_knowledge_doctor.py articles.csv --json --check
    python3 support_knowledge_doctor.py articles.csv --as-of 2026-11-18
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_STALE_DAYS = 365
DEFAULT_MIN_VIEWS = 1
DEFAULT_NEW_DAYS = 30

KNOWN_STATUSES = {"published", "draft", "archived"}

TIMESTAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
)


class Finding:
    """One audit finding for one article."""

    def __init__(self, article, rule, severity, message):
        self.article = article
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"article": self.article, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.article, self.message)


def parse_timestamp(text):
    """Parse a timestamp string into an aware datetime, or None.

    Accepts ISO 8601 with or without a timezone (a trailing Z is
    handled), plus a few common export formats. A naive timestamp
    is read as UTC. Returns None for an empty string or a value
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
        for fmt in TIMESTAMP_FORMATS:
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


def parse_count(text):
    """Parse a count string into an int, or None.

    Accepts plain integers with optional thousands
    separators. Returns None for an empty string, a value
    that is not an integer, or a negative number.
    """
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    cleaned = text.replace(",", "").strip()
    try:
        value = int(cleaned)
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def normalize_status(text):
    """Normalize a status to a canonical status string.

    Returns "published", "draft", or "archived", or an empty
    string for an unknown value. "live" counts as published
    and "unpublished" counts as draft.
    """
    if text is None:
        return ""
    status = text.strip().lower()
    status = status.replace("-", " ").replace("_", " ")
    status = " ".join(status.split())
    if status in ("published", "publish", "live", "public"):
        return "published"
    if status in ("draft", "unpublished", "in progress",
                  "wip"):
        return "draft"
    if status in ("archived", "archive", "retired archive"):
        return "archived"
    return ""


def find_column(header, names):
    """Return the first of names present in header, or None."""
    for name in names:
        if name in header:
            return name
    return None


def parse_csv(path, as_of):
    """Parse a help center article CSV export.

    Returns (articles, findings). Each article is a dict with
    the id, title, locale, created and updated dates, view
    and vote counts, status, author, and category. Rows with
    the wrong number of fields are reported as malformed-row
    errors and skipped, never a crash. A UTF-8 BOM header is
    handled. Extra columns are ignored.
    """
    findings = []
    articles = []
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
        id_column = find_column(header, ("article_id", "id",
                                         "article"))
        if id_column is None:
            raise ValueError(
                "%s has no article_id or id column (header is: %s)"
                % (path, ", ".join(header)))
        title_column = find_column(header, ("title", "article_title",
                                            "name"))
        if title_column is None:
            raise ValueError(
                "%s has no title column (header is: %s)"
                % (path, ", ".join(header)))
        created_column = find_column(
            header, ("created_at", "created", "date_created"))
        if created_column is None:
            raise ValueError(
                "%s has no created_at column (header is: %s)"
                % (path, ", ".join(header)))
        updated_column = find_column(
            header, ("updated_at", "updated", "last_updated",
                     "date_updated"))
        if updated_column is None:
            raise ValueError(
                "%s has no updated_at column (header is: %s)"
                % (path, ", ".join(header)))
        status_column = find_column(header, ("status",
                                             "article_status",
                                             "state"))
        if status_column is None:
            raise ValueError(
                "%s has no status column (header is: %s)"
                % (path, ", ".join(header)))
        locale_column = find_column(header, ("locale", "language",
                                             "lang"))
        views_column = find_column(header, ("views", "view_count",
                                            "page_views"))
        votes_up_column = find_column(
            header, ("votes_up", "upvotes", "helpful_votes",
                     "positive_votes"))
        votes_down_column = find_column(
            header, ("votes_down", "downvotes", "unhelpful_votes",
                     "negative_votes"))
        author_column = find_column(header, ("author", "author_name",
                                             "created_by"))
        category_column = find_column(
            header, ("category", "section", "collection"))
        seen_ids = set()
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
            article_id = cells[id_column]
            if not article_id:
                findings.append(Finding(
                    "row %d" % line_number, "missing-article-id",
                    "error",
                    "row has no article id, so the article "
                    "cannot be matched to a help center page"))
                article_id = "row %d" % line_number
            if article_id in seen_ids:
                findings.append(Finding(
                    article_id, "duplicate-article-id", "error",
                    "article id appears more than once in the "
                    "export"))
            else:
                seen_ids.add(article_id)
            title = cells[title_column]
            if not title:
                findings.append(Finding(
                    article_id, "missing-title", "error",
                    "article has no title, so readers cannot "
                    "tell what it covers"))
            created_raw = cells[created_column]
            created_at = None
            if not created_raw:
                findings.append(Finding(
                    article_id, "missing-created-date", "error",
                    "article has no created date, so its age "
                    "cannot be checked"))
            else:
                created_at = parse_timestamp(created_raw)
                if created_at is None:
                    findings.append(Finding(
                        article_id, "invalid-date", "error",
                        "created date %r is not a readable date"
                        % created_raw))
                elif created_at > as_of:
                    findings.append(Finding(
                        article_id, "future-timestamp", "error",
                        "created date %s is after the as-of date "
                        "%s" % (created_at.strftime("%Y-%m-%d %H:%M"),
                                as_of.strftime("%Y-%m-%d %H:%M"))))
            updated_raw = cells[updated_column]
            updated_at = None
            if not updated_raw:
                findings.append(Finding(
                    article_id, "missing-updated-date", "error",
                    "article has no updated date, so its "
                    "freshness cannot be checked"))
            else:
                updated_at = parse_timestamp(updated_raw)
                if updated_at is None:
                    findings.append(Finding(
                        article_id, "invalid-date", "error",
                        "updated date %r is not a readable date"
                        % updated_raw))
                elif updated_at > as_of:
                    findings.append(Finding(
                        article_id, "future-timestamp", "error",
                        "updated date %s is after the as-of date "
                        "%s" % (updated_at.strftime("%Y-%m-%d %H:%M"),
                                as_of.strftime("%Y-%m-%d %H:%M"))))
            if (created_at is not None and updated_at is not None
                    and updated_at < created_at):
                findings.append(Finding(
                    article_id, "updated-before-created", "error",
                    "article was updated on %s, before it was "
                    "created on %s, which cannot both be true"
                    % (updated_at.strftime("%Y-%m-%d"),
                       created_at.strftime("%Y-%m-%d"))))
            status_raw = cells[status_column]
            status = normalize_status(status_raw)
            if status_raw and not status:
                findings.append(Finding(
                    article_id, "invalid-status", "error",
                    "status %r is not a known article status "
                    "(published, draft, or archived)"
                    % status_raw))
            views = None
            if views_column is not None:
                views_raw = cells[views_column]
                if not views_raw:
                    findings.append(Finding(
                        article_id, "missing-count", "error",
                        "article has no view count recorded, so "
                        "its reach cannot be checked"))
                else:
                    views = parse_count(views_raw)
                    if views is None:
                        findings.append(Finding(
                            article_id, "invalid-count", "error",
                            "view count %r is not a non-negative "
                            "number" % views_raw))
            votes_up = None
            if votes_up_column is not None:
                votes_up_raw = cells[votes_up_column]
                if not votes_up_raw:
                    findings.append(Finding(
                        article_id, "missing-count", "error",
                        "article has no upvote count recorded, "
                        "so its rating cannot be checked"))
                else:
                    votes_up = parse_count(votes_up_raw)
                    if votes_up is None:
                        findings.append(Finding(
                            article_id, "invalid-count", "error",
                            "upvote count %r is not a "
                            "non-negative number" % votes_up_raw))
            votes_down = None
            if votes_down_column is not None:
                votes_down_raw = cells[votes_down_column]
                if not votes_down_raw:
                    findings.append(Finding(
                        article_id, "missing-count", "error",
                        "article has no downvote count recorded, "
                        "so its rating cannot be checked"))
                else:
                    votes_down = parse_count(votes_down_raw)
                    if votes_down is None:
                        findings.append(Finding(
                            article_id, "invalid-count", "error",
                            "downvote count %r is not a "
                            "non-negative number" % votes_down_raw))
            articles.append({
                "id": article_id,
                "title": title,
                "locale": (cells[locale_column]
                           if locale_column else ""),
                "created_at": created_at,
                "updated_at": updated_at,
                "views": views,
                "votes_up": votes_up,
                "votes_down": votes_down,
                "status": status,
                "status_raw": status_raw,
                "author": (cells[author_column]
                           if author_column else ""),
                "category": (cells[category_column]
                             if category_column else ""),
                "line": line_number})
    return articles, findings


def audit(articles, as_of,
          stale_days=DEFAULT_STALE_DAYS,
          min_views=DEFAULT_MIN_VIEWS,
          new_days=DEFAULT_NEW_DAYS):
    """Audit a parsed article list and return a list of findings."""
    findings = []
    for article in articles:
        article_id = article["id"]
        status = article["status"]
        if status not in ("published", "draft"):
            continue
        updated_at = article["updated_at"]
        created_at = article["created_at"]
        if updated_at is not None:
            age_days = (as_of - updated_at
                        ).total_seconds() / 86400.0
            if age_days > stale_days:
                if status == "published":
                    findings.append(Finding(
                        article_id, "stale-article", "error",
                        "article %r was last updated on %s, "
                        "%.1f days ago, so it is probably out of "
                        "date" % (article["title"] or article_id,
                                  updated_at.strftime("%Y-%m-%d"),
                                  age_days)))
                else:
                    findings.append(Finding(
                        article_id, "stale-draft", "warning",
                        "draft %r was last updated on %s, %.1f "
                        "days ago, so it is probably abandoned"
                        % (article["title"] or article_id,
                           updated_at.strftime("%Y-%m-%d"),
                           age_days)))
        if status != "published":
            continue
        is_new = False
        if created_at is not None:
            age_days = (as_of - created_at
                        ).total_seconds() / 86400.0
            is_new = age_days <= new_days
        if not is_new:
            views = article["views"]
            if views is not None and views < min_views:
                findings.append(Finding(
                    article_id, "zero-view-article", "warning",
                    "article %r has only %d views, below the %d "
                    "minimum, so almost nobody finds it"
                    % (article["title"] or article_id, views,
                       min_views)))
            votes_up = article["votes_up"]
            votes_down = article["votes_down"]
            if (votes_up is not None and votes_down is not None
                    and votes_up + votes_down == 0):
                findings.append(Finding(
                    article_id, "no-votes-article", "warning",
                    "article %r has no votes at all, so nobody "
                    "rates it"
                    % (article["title"] or article_id)))
            if (created_at is not None and updated_at is not None
                    and updated_at == created_at):
                findings.append(Finding(
                    article_id, "never-updated-article", "warning",
                    "article %r was never updated since it was "
                    "created on %s"
                    % (article["title"] or article_id,
                       created_at.strftime("%Y-%m-%d"))))
    return findings


def summarize(articles, findings, as_of,
              stale_days=DEFAULT_STALE_DAYS):
    """Return the summary counts for an article list and findings."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    article_ids = set(item["id"] for item in articles)
    articles_with_errors = set()
    for item in findings:
        if item.severity == "error" and item.article in article_ids:
            articles_with_errors.add(item.article)
    healthy = sum(1 for item in articles
                  if item["id"] not in articles_with_errors)

    def count_rule(rule):
        return sum(1 for item in findings if item.rule == rule)

    total_views = sum(item["views"] or 0 for item in articles)
    per_status = []
    statuses = {}
    for article in articles:
        status = article["status"] or "unknown"
        statuses.setdefault(status, []).append(article)
    for status in sorted(statuses):
        status_articles = statuses[status]
        status_errors = sum(
            1 for item in findings
            if item.severity == "error"
            and item.article in
            set(other["id"] for other in status_articles))
        per_status.append({
            "status": status,
            "articles": len(status_articles),
            "errors": status_errors})
    return {"articles": len(articles),
            "findings": len(findings),
            "errors": errors,
            "warnings": warnings,
            "healthy_articles": healthy,
            "articles_with_errors": len(articles) - healthy,
            "stale_articles": count_rule("stale-article"),
            "zero_view_articles": count_rule("zero-view-article"),
            "no_votes_articles": count_rule("no-votes-article"),
            "never_updated_articles": count_rule(
                "never-updated-article"),
            "stale_drafts": count_rule("stale-draft"),
            "total_views": total_views,
            "per_status": per_status}


def render_text(articles, findings, summary):
    """Render the text report."""
    lines = [str(item) for item in findings]
    lines.append("")
    lines.append("Articles: %(articles)d, findings: %(findings)d, "
                 "errors: %(errors)d, warnings: %(warnings)d"
                 % summary)
    lines.append("Healthy articles: %(healthy_articles)d of "
                 "%(articles)d articles" % summary)
    lines.append("Stale articles: %(stale_articles)d, zero-view "
                 "articles: %(zero_view_articles)d, articles with "
                 "no votes: %(no_votes_articles)d, never-updated "
                 "articles: %(never_updated_articles)d, stale "
                 "drafts: %(stale_drafts)d, total views: "
                 "%(total_views)d" % summary)
    lines.append("")
    lines.append("Per-status summary:")
    for row in summary["per_status"]:
        lines.append(
            "%s: %d articles, %d errors"
            % (row["status"], row["articles"], row["errors"]))
    if summary["findings"] == 0:
        lines.append("")
        lines.append("All articles clean.")
    return "\n".join(lines) + "\n"


def render_json(articles, findings, summary):
    """Render the JSON report."""
    report = dict(summary)
    report["findings"] = [item.as_dict() for item in findings]
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="support-knowledge-doctor",
        description="Audit a help center article CSV export "
                    "for stale articles, zero-view articles, "
                    "articles with no votes, and articles never "
                    "updated.")
    parser.add_argument("csv_file", help="help center article "
                        "CSV export to audit")
    parser.add_argument("--stale-days", type=int,
                        default=DEFAULT_STALE_DAYS,
                        help="an article not updated within this "
                        "many days counts as stale "
                        "(default: %d)" % DEFAULT_STALE_DAYS)
    parser.add_argument("--min-views", type=int,
                        default=DEFAULT_MIN_VIEWS,
                        help="a published article with fewer views "
                        "than this counts as zero-view "
                        "(default: %d)" % DEFAULT_MIN_VIEWS)
    parser.add_argument("--new-days", type=int,
                        default=DEFAULT_NEW_DAYS,
                        help="an article created within this many "
                        "days is too new to count as zero-view, "
                        "no-votes, or never-updated "
                        "(default: %d)" % DEFAULT_NEW_DAYS)
    parser.add_argument("--as-of", default=None,
                        help="date to compare timestamps against, "
                        "for example 2026-11-18 (default: now)")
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
    if args.min_views < 0:
        print("error: --min-views must be at least 0",
              file=sys.stderr)
        return 2
    if args.new_days < 0:
        print("error: --new-days must be at least 0",
              file=sys.stderr)
        return 2
    if args.as_of is None:
        as_of = datetime.now(timezone.utc)
    else:
        as_of = parse_timestamp(args.as_of)
        if as_of is None:
            print("error: --as-of %r is not a readable date"
                  % args.as_of, file=sys.stderr)
            return 2
    try:
        articles, findings = parse_csv(args.csv_file, as_of)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    findings.extend(audit(articles, as_of,
                          stale_days=args.stale_days,
                          min_views=args.min_views,
                          new_days=args.new_days))
    summary = summarize(articles, findings, as_of,
                        stale_days=args.stale_days)
    if args.json:
        report = render_json(articles, findings, summary)
    else:
        report = render_text(articles, findings, summary)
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
