"""WordPress terms and taxonomy audit CLI.

Reads a WordPress terms CSV export (one row per
term: term id, name, slug, taxonomy, post count,
optional parent id, parent slug, description,
and created date) and audits it for the term
problems that WordPress taxonomy cleanup guides
flag: duplicate slugs in one taxonomy, the same
slug in two taxonomies, near-duplicate names
that should be merged, the same name used as
both a category and a tag, empty terms with no
posts, single-post terms, the default
Uncategorized category still in use, orphaned
child terms, self-parent terms, parent cycles,
invalid slugs, names with surrounding
whitespace, hierarchies deeper than a cap,
categories with no description, and non-default
terms reusing the reserved uncategorized slug.
With an optional posts CSV it also flags posts
with too many tags, posts with too many
categories, and posts whose only category is
Uncategorized.

WordPress has no native term export, so the
export comes from WP All Export or a short
WP-CLI snippet; both are documented in the
README. A site that has run for years usually
collects near-duplicate tags (SEO Tips,
seo-tips, seo tips, SEO Tip), empty tags from
one-off posts, and a deep category tree that
grew one level at a time. Merging the
duplicates and deleting the empty terms makes
the category and tag admin screens usable
again, and stops new posts picking the wrong
variant of a term. WP-CLI lists terms but
never judges them, and the term admin screens
show one term at a time, so this tool audits
the whole export offline, before anything is
merged or deleted, and suggests the canonical
term for each merge group.

Each problem is a finding with a subject (a
term, a term id, a row number, or a post), a
rule code, a severity (error, warning, or
info), and a message. Errors are duplicate
slugs, orphaned children, self-parent terms,
parent cycles, invalid slugs, whitespace
names, missing taxonomies, invalid taxonomies,
and bad data; warnings are slug collisions,
near-duplicates, category-tag collisions,
empty terms, uncategorized in use, deep
hierarchies, reserved slugs, missing counts,
and post problems; info is single-post terms
and missing descriptions. --check exits 1
when any error is found, --strict also fails
on warnings, --empty-error escalates empty
terms to errors, and --require-descriptions
escalates missing descriptions to warnings.

Judgment calls, all documented here and in
the README and CHANGELOG:

* Name normalization for near-duplicate
  detection lowercases the name, strips
  leading and trailing whitespace, replaces
  hyphens and underscores with a space,
  collapses internal whitespace, then strips
  a trailing s from each word unless the word
  ends in ss, so "SEO Tips", "seo-tips",
  "seo tips", and "SEO Tip" all normalize to
  "seo tip", while "guides" and "guide-posts"
  stay different ("guide" versus "guide
  post"). The per-word plural strip can
  collide words that are not plurals, for
  example "news" normalizes to "new"; that is
  a known limitation of the simple rule, and
  the Levenshtein-based fuzzy check is a
  seeded good first issue.
* A duplicate slug is the same slug twice in
  one taxonomy, compared case-insensitively,
  so "seo-tips" and "SEO-Tips" in the same
  taxonomy are one duplicate-slug error after
  lowercase normalization, and the uppercase
  one is also an invalid-slug error. Empty
  slugs are excluded from duplicate and
  collision grouping, since they are already
  invalid-slug errors.
* A near-duplicate merge group is two or more
  terms in one taxonomy with the same
  normalized name key but different term ids.
  The canonical term is the one with the
  highest post count, ties break by lowest
  term id, and the combined post count is the
  sum of the group. A term whose name has
  surrounding whitespace still joins its
  merge group, since normalization trims it.
* A slug collision is the same slug in two
  different taxonomies, compared
  case-insensitively, one warning per slug.
  A category-tag collision is the same
  normalized name used as both a category and
  a tag, one warning per name, so a "guides"
  category and a "guides" tag produce both a
  slug collision and a category-tag collision,
  while "guides" and "guide-posts" produce
  neither.
* An empty term is a term with a count of 0.
  A single-post term is a term with a count of
  exactly 1, info by default and warning with
  --strict. A blank count is treated as 0 with
  a taxonomy.missing-count warning, while a
  count that is not a whole number is a usage
  error, exit code 2, since the export cannot
  be trusted. A negative count is also a usage
  error, exit code 2.
* The default category is the category term
  with the slug uncategorized and the lowest
  term id. It is flagged by
  taxonomy.uncategorized-used when its count
  is greater than 0, and it is the one term
  exempt from taxonomy.reserved-slug. Any
  other term using the slug uncategorized, in
  any taxonomy, is a reserved-slug warning.
* An orphaned child is a term whose parent id
  is set but no row has that term id. An empty
  parent id means top-level and is never an
  orphan. A self-parent term (parent id equal
  to its own term id) is an error, not a
  cycle, and the cycle walk stops at a
  self-parent link. A parent cycle is reported
  once per cycle, listing term ids in order
  starting from the lowest term id in the
  cycle, for example "17 -> 18 -> 17". A
  chain that leads into a cycle reports the
  cycle once, not once per term in the chain.
* Depth counts edges from a top-level term, so
  a direct child of a top-level term has depth
  1. A term deeper than --max-depth (default
  3) warns, so depth exactly 3 passes and
  depth 4 fails. Depth is computed for every
  term with a resolvable parent chain, in any
  taxonomy, not only categories, since custom
  taxonomies can be hierarchical too. A term
  in a cycle, a self-parent term, or a term
  whose chain leads into a cycle has no
  defined depth and skips the check. An
  orphaned child counts as depth 1, one edge
  to a parent that does not exist.
* A missing description is a category term
  with a blank description, info by default
  and warning with --require-descriptions.
  Tags and custom taxonomies are never
  flagged, since descriptions are rarely
  written for them.
* A taxonomy value is category, post_tag, or
  any custom taxonomy slug (letters, digits,
  underscore, hyphen). An empty taxonomy is
  a taxonomy.missing-taxonomy error. A
  taxonomy value containing spaces or
  uppercase letters is a
  taxonomy.invalid-taxonomy error. Other
  characters are not checked, since the
  export is trusted to carry real taxonomy
  slugs.
* Parent resolution is by term id only, in
  any taxonomy. The optional parent_slug
  column is accepted and ignored, since
  parent id is authoritative and slugs can
  repeat across taxonomies.
* Post checks need a posts CSV with post id,
  categories, and tags columns, where
  categories and tags are semicolon-separated
  slugs. A post with more than --max-tags
  (default 10) tags warns, so exactly 10 tags
  passes and 11 fails; a post with more than
  --max-categories (default 3) categories
  warns, so exactly 3 passes and 4 fails; a
  post whose only category is uncategorized
  warns. A post with an empty categories list
  is not flagged as uncategorized-only, since
  the export says nothing about its category.
  Post slugs are not checked against the terms
  export, since a posts export can predate the
  terms export. Without --posts the three post
  checks are skipped with the note "post
  checks skipped (no posts file)". With
  --taxonomy, the post checks run only for the
  matching kind: post_tag runs the tag check
  only, category runs the category checks
  only, and any other taxonomy runs none.
* --taxonomy filters the terms before any
  check runs, so cross-taxonomy checks cannot
  fire when only one taxonomy is audited.
* A duplicate term id is a
  taxonomy.duplicate-term-id error, one per
  extra row, and both rows are still audited.
  Parent lookups use the first row with a
  given term id.
* Rows with the wrong number of fields, no
  term id, a term id that is not a whole
  number, or a blank name are reported as
  bad-data errors and skipped, one finding
  each, so one bad row never crashes the run.
  A row with a blank slug is kept and flagged
  as an invalid slug.
* Only term_id, name, slug, taxonomy, and
  count are required. The other columns are
  optional, and the checks that need a missing
  column are skipped. Header names must match
  exactly (lowercase, underscores); WP All
  Export header variants are a seeded good
  first issue.
* --as-of only appears in the report header;
  it changes no check. A date-only value
  means the export date it labels.
* Findings are grouped by severity and code
  in the text report, with a count, a one-line
  fix, and up to 5 example subjects, since a
  site can have hundreds of empty terms and
  listing each one would bury the merge
  groups, the empty-terms table, and the
  orphan and cycle table that carry the
  detail. The JSON report carries both the
  grouped list and the full detail list.

Zero dependencies, Python 3.9 or newer, standard
library only.

Usage:
    python3 wp_taxonomy_doctor.py examples/sample.csv --as-of 2026-12-10
    python3 wp_taxonomy_doctor.py terms.csv --posts posts.csv --check
    python3 wp_taxonomy_doctor.py terms.csv --taxonomy post_tag --json
"""

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone

__version__ = "1.0.0"

DEFAULT_MAX_TAGS = 10
DEFAULT_MAX_CATEGORIES = 3
DEFAULT_MAX_DEPTH = 3
DEFAULT_TAXONOMY = "uncategorized"
RESERVED_SLUG = "uncategorized"

SLUG_PATTERN = re.compile(r"[a-z0-9-]+")
TAXONOMY_PATTERN = re.compile(r"[a-z0-9_-]+")

FIXES = {
    "taxonomy.duplicate-slug": "Keep one term per slug in each taxonomy and merge the rest into it.",
    "taxonomy.slug-collision": "Give the term a different slug in one taxonomy, or move the posts to one of them.",
    "taxonomy.near-duplicate": "Merge the group into the canonical term and delete the duplicates.",
    "taxonomy.category-tag-collision": "Use the name as a category or a tag, not both, and merge the posts onto one.",
    "taxonomy.empty-term": "Delete the term, or assign it to posts that need it.",
    "taxonomy.single-post-term": "Check whether the term earns its place, or merge it into a broader term.",
    "taxonomy.uncategorized-used": "Assign the posts a real category and leave Uncategorized empty.",
    "taxonomy.orphan-child": "Point the term at a parent that exists, or make it top-level.",
    "taxonomy.self-parent": "Clear the parent, or point the term at a real parent.",
    "taxonomy.parent-cycle": "Break the cycle by clearing one parent link in the loop.",
    "taxonomy.invalid-slug": "Rewrite the slug with lowercase letters, digits, and hyphens only.",
    "taxonomy.whitespace-name": "Trim the leading and trailing spaces from the name.",
    "taxonomy.deep-hierarchy": "Flatten the tree, or merge a level into its parent.",
    "taxonomy.missing-description": "Write a short description for the category.",
    "taxonomy.over-tagged-post": "Remove tags from the post until it is under the limit.",
    "taxonomy.over-categorized-post": "Remove categories from the post until it is under the limit.",
    "taxonomy.uncategorized-only-post": "Assign the post a real category.",
    "taxonomy.reserved-slug": "Rename the term so it does not reuse the default category slug.",
    "taxonomy.missing-count": "Re-export with a count for every term.",
    "taxonomy.missing-taxonomy": "Fill in the taxonomy for the term.",
    "taxonomy.invalid-taxonomy": "Rewrite the taxonomy with lowercase letters, digits, underscores, and hyphens only.",
    "taxonomy.malformed-row": "Fix the row so it has the same number of fields as the header.",
    "taxonomy.invalid-parent-id": "Give the term a whole-number parent id, or leave it blank for top-level.",
    "taxonomy.invalid-term-id": "Give the row a whole-number term id.",
    "taxonomy.missing-name": "Give the row a term name.",
    "taxonomy.duplicate-term-id": "Keep one row per term id and remove the extra row.",
    "taxonomy.malformed-post-row": "Fix the post row so it has the same number of fields as the header.",
    "taxonomy.invalid-post-id": "Give the post row a whole-number post id.",
}


class Finding:
    """One audit finding for one term, row, or post."""

    def __init__(self, subject, rule, severity, message, term_id=None):
        self.subject = subject
        self.rule = rule
        self.severity = severity
        self.message = message
        # The term id a parse-time finding belongs to,
        # or None when it belongs to no term. A
        # --taxonomy filter drops findings whose term
        # was filtered out, but keeps row-level
        # findings, which carry no taxonomy.
        self.term_id = term_id

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"subject": self.subject, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.subject, self.message)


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


def parse_positive_int_arg(text):
    """Parse a positive integer CLI argument."""
    value = parse_nonneg_int_arg(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(
            "value must be greater than 0")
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


def normalize_name(name):
    """Return the normalized name key used for duplicate detection.

    Lowercases the name, strips leading and
    trailing whitespace, replaces hyphens and
    underscores with a space, collapses internal
    whitespace, then strips a trailing s from
    each word unless the word ends in ss, so
    "SEO Tips", "seo-tips", "seo tips", and
    "SEO Tip" all normalize to "seo tip".
    """
    key = name.strip().lower()
    key = re.sub(r"[-_]+", " ", key)
    key = re.sub(r"\s+", " ", key).strip()
    words = []
    for word in key.split(" "):
        if (len(word) > 1 and word.endswith("s")
                and not word.endswith("ss")):
            word = word[:-1]
        words.append(word)
    return " ".join(words)


def is_valid_slug(slug):
    """Return True when a slug is lowercase letters, digits, and hyphens."""
    return bool(slug) and SLUG_PATTERN.fullmatch(slug) is not None


def parse_count(text, line_number):
    """Parse a post count into a whole number, or raise ValueError.

    A blank count is handled by the caller, which
    treats it as 0 with a missing-count warning.
    A non-integer or negative count is a usage
    error, since the export cannot be trusted.
    """
    stripped = text.strip()
    try:
        value = int(stripped)
    except ValueError:
        raise ValueError(
            "row %d has a count of %r, which is not a whole "
            "number" % (line_number, text))
    if value < 0:
        raise ValueError(
            "row %d has a negative count of %d"
            % (line_number, value))
    return value


def parse_term_id(text):
    """Parse a term id into a whole number, or None."""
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


def parse_parent_id(text):
    """Parse a parent id into a whole number, or None.

    Returns None for a blank value, which means
    top-level, and for a value that is not a
    whole number, which the caller reports.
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


def parse_terms(handle):
    """Parse a WordPress terms CSV export.

    Returns (terms, findings, rows_read). Each
    term is a dict with the term id, name, slug,
    taxonomy, count, parent id, parent slug,
    description, created date, and file line
    number. Rows with the wrong number of fields,
    no term id, a term id that is not a whole
    number, or a blank name are reported as
    errors and skipped, never a crash. A blank
    count is treated as 0 with a missing-count
    warning. A count that is not a whole number
    or is negative raises ValueError, which is a
    usage error, exit code 2. A UTF-8 BOM header
    is handled, as are CRLF line endings and
    quoted commas. Extra columns are ignored.
    Only term_id, name, slug, taxonomy, and
    count are required; the other columns are
    optional, and the checks that need a missing
    column are skipped.
    """
    findings = []
    terms = []
    rows_read = 0
    reader = csv.reader(handle)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("input is empty, no header row found")
    except csv.Error as exc:
        raise ValueError("input is not a readable CSV file: %s" % exc)
    header = [name.strip().lstrip("\ufeff") for name in header]
    term_id_column = find_column(header, ("term_id",))
    name_column = find_column(header, ("name",))
    slug_column = find_column(header, ("slug",))
    taxonomy_column = find_column(header, ("taxonomy",))
    count_column = find_column(header, ("count",))
    parent_id_column = find_column(header, ("parent_id",))
    parent_slug_column = find_column(header, ("parent_slug",))
    description_column = find_column(header, ("description",))
    created_column = find_column(
        header, ("created_date", "created", "date"))
    missing = [label for label, column in (
        ("term_id", term_id_column), ("name", name_column),
        ("slug", slug_column), ("taxonomy", taxonomy_column),
        ("count", count_column)) if column is None]
    if missing:
        raise ValueError(
            "input is missing required column(s): %s "
            "(header is: %s)"
            % (", ".join(missing), ", ".join(header)))
    seen_term_ids = set()
    for line_number, row in enumerate(reader, start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        rows_read += 1
        if len(row) != len(header):
            findings.append(Finding(
                "row %d" % line_number,
                "taxonomy.malformed-row", "error",
                "row has %d fields but the header has %d, "
                "so the row was skipped" % (len(row), len(header))))
            continue
        cells = dict(zip(header, row))
        subject = "row %d" % line_number
        term_id = parse_term_id(cells[term_id_column])
        if term_id is None:
            findings.append(Finding(
                subject, "taxonomy.invalid-term-id", "error",
                "term id %r is not a whole number, so the "
                "row was skipped" % cells[term_id_column]))
            continue
        name = cells[name_column]
        if not name.strip():
            findings.append(Finding(
                subject, "taxonomy.missing-name", "error",
                "row has no term name, so it was skipped"))
            continue
        if term_id in seen_term_ids:
            findings.append(Finding(
                "term %d" % term_id,
                "taxonomy.duplicate-term-id", "error",
                "term id %d appears more than once in the "
                "export, so the extra row is suspect"
                % term_id, term_id=term_id))
        else:
            seen_term_ids.add(term_id)
        count_text = cells[count_column]
        if not count_text.strip():
            findings.append(Finding(
                "term %d (%s)" % (term_id, name.strip()),
                "taxonomy.missing-count", "warning",
                "term %d (%s) has a blank count, so it was "
                "treated as 0; re-export with a count for "
                "every term" % (term_id, name.strip()),
                term_id=term_id))
            count = 0
        else:
            count = parse_count(count_text, line_number)
        parent_id = None
        parent_id_invalid = False
        if parent_id_column is not None:
            raw_parent = cells[parent_id_column]
            if raw_parent.strip():
                parent_id = parse_parent_id(raw_parent)
                if parent_id is None:
                    parent_id_invalid = True
        if parent_id_invalid:
            findings.append(Finding(
                "term %d (%s)" % (term_id, name.strip()),
                "taxonomy.invalid-parent-id", "error",
                "term %d (%s) has a parent id of %r, which "
                "is not a whole number, so it was treated "
                "as top-level"
                % (term_id, name.strip(), cells[parent_id_column]),
                term_id=term_id))
        terms.append({
            "term_id": term_id,
            "name": name,
            "slug": cells[slug_column],
            "taxonomy": cells[taxonomy_column],
            "count": count,
            "parent_id": parent_id,
            "parent_slug": (cells[parent_slug_column]
                            if parent_slug_column else ""),
            "description": (cells[description_column]
                            if description_column else ""),
            "created_date": (cells[created_column]
                             if created_column else ""),
            "line": line_number})
    return terms, findings, rows_read


def parse_posts(handle):
    """Parse a WordPress posts CSV export.

    Returns (posts, findings). Each post is a
    dict with the post id, title, category slugs,
    and tag slugs. Categories and tags are
    semicolon-separated slugs. Rows with the
    wrong number of fields or a post id that is
    not a whole number are reported as errors
    and skipped. A missing post_id, categories,
    or tags column raises ValueError, which is a
    usage error, exit code 2.
    """
    findings = []
    posts = []
    reader = csv.reader(handle)
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("posts file is empty, no header row found")
    except csv.Error as exc:
        raise ValueError(
            "posts file is not a readable CSV file: %s" % exc)
    header = [name.strip().lstrip("\ufeff") for name in header]
    post_id_column = find_column(header, ("post_id",))
    title_column = find_column(
        header, ("post_title", "title"))
    categories_column = find_column(header, ("categories",))
    tags_column = find_column(header, ("tags",))
    missing = [label for label, column in (
        ("post_id", post_id_column),
        ("categories", categories_column),
        ("tags", tags_column)) if column is None]
    if missing:
        raise ValueError(
            "posts file is missing required column(s): %s "
            "(header is: %s)"
            % (", ".join(missing), ", ".join(header)))
    for line_number, row in enumerate(reader, start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) != len(header):
            findings.append(Finding(
                "post row %d" % line_number,
                "taxonomy.malformed-post-row", "error",
                "post row has %d fields but the header has "
                "%d, so the row was skipped"
                % (len(row), len(header))))
            continue
        cells = dict(zip(header, row))
        post_id = parse_term_id(cells[post_id_column])
        if post_id is None:
            findings.append(Finding(
                "post row %d" % line_number,
                "taxonomy.invalid-post-id", "error",
                "post id %r is not a whole number, so the "
                "row was skipped" % cells[post_id_column]))
            continue
        categories = [slug.strip() for slug in
                      cells[categories_column].split(";")
                      if slug.strip()]
        tags = [slug.strip() for slug in
                cells[tags_column].split(";")
                if slug.strip()]
        posts.append({
            "post_id": post_id,
            "title": (cells[title_column]
                      if title_column else ""),
            "categories": categories,
            "tags": tags,
            "line": line_number})
    return posts, findings


def term_label(term):
    """Return the display label for a term."""
    return "term %d (%s)" % (term["term_id"], term["name"].strip())


def find_cycles(terms_by_id):
    """Return the parent cycles as lists of term ids.

    Each cycle is listed once, in order, starting
    from the lowest term id in the cycle and
    ending with that id again, for example
    [17, 18, 17]. A self-parent link stops the
    walk, since it is a self-parent error, not a
    cycle. A chain that leads into a cycle
    reports the cycle once.
    """
    cycles = {}
    for term in terms_by_id.values():
        path = []
        index = {}
        current = term
        while current is not None:
            term_id = current["term_id"]
            if term_id in index:
                core = path[index[term_id]:]
                key = frozenset(core)
                if key not in cycles:
                    start = core.index(min(core))
                    rotated = core[start:] + core[:start]
                    cycles[key] = rotated + [rotated[0]]
                break
            index[term_id] = len(path)
            path.append(term_id)
            parent_id = current["parent_id"]
            if parent_id is None:
                break
            if parent_id == term_id:
                break
            current = terms_by_id.get(parent_id)
    return list(cycles.values())


def term_depth(term, terms_by_id, memo):
    """Return the depth of a term in edges from top-level, or None.

    A top-level term has depth 0, a direct child
    has depth 1. A term in a cycle, a self-parent
    term, or a term whose chain leads into a
    cycle has no defined depth and returns None.
    An orphaned child counts as depth 1, one edge
    to a parent that does not exist.
    """
    term_id = term["term_id"]
    if term_id in memo:
        return memo[term_id]
    depth = 0
    current = term
    seen = set()
    while True:
        parent_id = current["parent_id"]
        if parent_id is None:
            break
        if parent_id == current["term_id"]:
            depth = None
            break
        if parent_id in seen:
            depth = None
            break
        seen.add(current["term_id"])
        depth += 1
        parent = terms_by_id.get(parent_id)
        if parent is None:
            break
        current = parent
    memo[term_id] = depth
    return depth

def check_duplicate_slug(terms):
    """Flag the same slug twice in one taxonomy, case-insensitively.

    One error per extra term beyond the first,
    where the first is the lowest term id. Empty
    slugs are excluded, since they are already
    invalid-slug errors.
    """
    findings = []
    groups = {}
    order = []
    for term in terms:
        slug = term["slug"].strip().lower()
        if not slug:
            continue
        key = (term["taxonomy"], slug)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(term)
    for key in order:
        group = sorted(groups[key], key=lambda item: item["term_id"])
        if len(group) < 2:
            continue
        first = group[0]
        for extra in group[1:]:
            findings.append(Finding(
                term_label(extra), "taxonomy.duplicate-slug", "error",
                "term %d (%s) uses slug %r in taxonomy %r, "
                "which term %d (%s) already uses, so merge "
                "the posts onto one term and delete the other"
                % (extra["term_id"], extra["name"].strip(),
                   extra["slug"], extra["taxonomy"],
                   first["term_id"], first["name"].strip())))
    return findings


def check_slug_collision(terms):
    """Flag the same slug in two different taxonomies.

    Compared case-insensitively, one warning per
    slug. Empty slugs are excluded.
    """
    findings = []
    groups = {}
    order = []
    for term in terms:
        slug = term["slug"].strip().lower()
        if not slug:
            continue
        if slug not in groups:
            groups[slug] = []
            order.append(slug)
        groups[slug].append(term)
    for slug in order:
        group = groups[slug]
        taxonomies = []
        for term in group:
            if term["taxonomy"] not in taxonomies:
                taxonomies.append(term["taxonomy"])
        if len(taxonomies) < 2:
            continue
        findings.append(Finding(
            "slug %s" % slug, "taxonomy.slug-collision", "warning",
            "slug %r is used in taxonomies %s, so a post "
            "can pick the wrong one; rename it in one "
            "taxonomy"
            % (slug, ", ".join(sorted(taxonomies)))))
    return findings


def merge_groups(terms):
    """Return the near-duplicate merge groups.

    Each group is a dict with the normalized name
    key, the canonical term, the duplicate terms,
    and the combined post count. A group is two
    or more terms in one taxonomy with the same
    normalized name key but different term ids.
    The canonical term has the highest count,
    ties break by lowest term id.
    """
    groups = {}
    order = []
    for term in terms:
        key = (term["taxonomy"], normalize_name(term["name"]))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(term)
    result = []
    for key in order:
        members = groups[key]
        term_ids = {term["term_id"] for term in members}
        if len(term_ids) < 2:
            continue
        ordered = sorted(members, key=lambda item: (
            -item["count"], item["term_id"]))
        canonical = ordered[0]
        result.append({
            "taxonomy": key[0],
            "key": key[1],
            "canonical": canonical,
            "duplicates": ordered[1:],
            "combined_count": sum(
                term["count"] for term in members)})
    return result


def check_near_duplicate(groups):
    """Flag near-duplicate merge groups, one warning per group."""
    findings = []
    for group in groups:
        canonical = group["canonical"]
        findings.append(Finding(
            term_label(canonical), "taxonomy.near-duplicate", "warning",
            "terms %s share the name %r in taxonomy %r, "
            "so merge them into %s and delete the rest"
            % (", ".join(str(term["term_id"])
                         for term in
                         [canonical] + group["duplicates"]),
               canonical["name"].strip(), group["taxonomy"],
               term_label(canonical))))
    return findings


def check_category_tag_collision(terms):
    """Flag the same normalized name as both a category and a tag.

    One warning per name. "guides" and
    "guide-posts" are not a collision.
    """
    findings = []
    by_key = {}
    for term in terms:
        key = normalize_name(term["name"])
        by_key.setdefault(key, set()).add(term["taxonomy"])
    for key in sorted(by_key):
        taxonomies = by_key[key]
        if "category" in taxonomies and "post_tag" in taxonomies:
            findings.append(Finding(
                "name %s" % key,
                "taxonomy.category-tag-collision", "warning",
                "name %r is used as both a category and a "
                "tag, so pick one home for it and merge the "
                "posts onto it" % key))
    return findings


def check_empty_term(terms, empty_error):
    """Flag terms with a count of 0."""
    findings = []
    for term in terms:
        if term["count"] != 0:
            continue
        severity = "error" if empty_error else "warning"
        findings.append(Finding(
            term_label(term), "taxonomy.empty-term", severity,
            "term %d (%s) has no posts assigned, so delete "
            "it or assign it to posts that need it"
            % (term["term_id"], term["name"].strip())))
    return findings


def check_single_post_term(terms, strict):
    """Flag terms with a count of exactly 1.

    Info by default, warning with --strict.
    """
    findings = []
    for term in terms:
        if term["count"] != 1:
            continue
        severity = "warning" if strict else "info"
        findings.append(Finding(
            term_label(term), "taxonomy.single-post-term", severity,
            "term %d (%s) has only one post assigned, so "
            "check whether it earns its place or merge it "
            "into a broader term"
            % (term["term_id"], term["name"].strip())))
    return findings


def check_uncategorized_used(terms):
    """Flag the default category when it still has posts."""
    findings = []
    for term in terms:
        if term["taxonomy"] != "category":
            continue
        if term["slug"].strip().lower() != RESERVED_SLUG:
            continue
        if term["count"] <= 0:
            continue
        findings.append(Finding(
            term_label(term), "taxonomy.uncategorized-used", "warning",
            "the default category %s still has %d posts "
            "assigned, so assign them a real category and "
            "leave Uncategorized empty"
            % (term["name"].strip(), term["count"])))
    return findings


def check_orphan_child(terms, terms_by_id):
    """Flag terms whose parent id matches no term."""
    findings = []
    for term in terms:
        parent_id = term["parent_id"]
        if parent_id is None:
            continue
        if parent_id not in terms_by_id:
            findings.append(Finding(
                term_label(term), "taxonomy.orphan-child", "error",
                "term %d (%s) has parent id %d, which matches "
                "no term in the export, so point it at a "
                "parent that exists or make it top-level"
                % (term["term_id"], term["name"].strip(), parent_id)))
    return findings


def check_self_parent(terms):
    """Flag terms whose parent id is their own term id."""
    findings = []
    for term in terms:
        if (term["parent_id"] is not None
                and term["parent_id"] == term["term_id"]):
            findings.append(Finding(
                term_label(term), "taxonomy.self-parent", "error",
                "term %d (%s) is its own parent, so clear "
                "the parent or point it at a real parent"
                % (term["term_id"], term["name"].strip())))
    return findings


def check_parent_cycle(cycles, terms_by_id):
    """Flag parent cycles, one error per cycle."""
    findings = []
    for cycle in cycles:
        first = terms_by_id[cycle[0]]
        path = " -> ".join(str(term_id) for term_id in cycle)
        findings.append(Finding(
            "cycle %s" % path, "taxonomy.parent-cycle", "error",
            "parent chain loops back on itself (%s), so "
            "break the cycle by clearing one parent link "
            "in the loop; term %d is %s"
            % (path, first["term_id"], first["name"].strip())))
    return findings


def check_invalid_slug(terms):
    """Flag slugs with uppercase, spaces, or other bad characters."""
    findings = []
    for term in terms:
        slug = term["slug"]
        if not is_valid_slug(slug):
            findings.append(Finding(
                term_label(term), "taxonomy.invalid-slug", "error",
                "term %d (%s) has slug %r, which is not "
                "lowercase letters, digits, and hyphens "
                "only, so rewrite it"
                % (term["term_id"], term["name"].strip(), slug)))
    return findings


def check_whitespace_name(terms):
    """Flag names with leading or trailing whitespace."""
    findings = []
    for term in terms:
        name = term["name"]
        if name != name.strip():
            findings.append(Finding(
                term_label(term), "taxonomy.whitespace-name", "error",
                "term %d has a name with leading or trailing "
                "whitespace, so trim it"
                % term["term_id"]))
    return findings


def check_deep_hierarchy(terms, terms_by_id, max_depth):
    """Flag terms deeper than --max-depth.

    Depth counts edges from top-level, so depth
    exactly max-depth passes and one deeper
    warns. Terms with no defined depth skip the
    check.
    """
    findings = []
    memo = {}
    for term in terms:
        depth = term_depth(term, terms_by_id, memo)
        if depth is None:
            continue
        if depth > max_depth:
            findings.append(Finding(
                term_label(term), "taxonomy.deep-hierarchy", "warning",
                "term %d (%s) sits at depth %d, deeper than "
                "the --max-depth limit of %d, so flatten the "
                "tree or merge a level into its parent"
                % (term["term_id"], term["name"].strip(),
                   depth, max_depth)))
    return findings


def check_missing_description(terms, require_descriptions):
    """Flag categories with no description.

    Info by default, warning with
    --require-descriptions. Tags and custom
    taxonomies are never flagged.
    """
    findings = []
    for term in terms:
        if term["taxonomy"] != "category":
            continue
        if term["description"].strip():
            continue
        severity = "warning" if require_descriptions else "info"
        findings.append(Finding(
            term_label(term), "taxonomy.missing-description", severity,
            "category %d (%s) has no description, so write "
            "a short one"
            % (term["term_id"], term["name"].strip())))
    return findings


def check_reserved_slug(terms):
    """Flag non-default terms reusing the uncategorized slug.

    The default term is the category term with
    the slug uncategorized and the lowest term
    id; every other term with that slug warns.
    """
    findings = []
    default_id = None
    for term in sorted(terms, key=lambda item: item["term_id"]):
        if (term["taxonomy"] == "category"
                and term["slug"].strip().lower() == RESERVED_SLUG):
            default_id = term["term_id"]
            break
    for term in terms:
        if term["slug"].strip().lower() != RESERVED_SLUG:
            continue
        if term["term_id"] == default_id:
            continue
        findings.append(Finding(
            term_label(term), "taxonomy.reserved-slug", "warning",
            "term %d (%s) in taxonomy %r uses the reserved "
            "slug %r, so rename it"
            % (term["term_id"], term["name"].strip(),
               term["taxonomy"], term["slug"])))
    return findings


def check_taxonomy_value(terms):
    """Flag empty taxonomies and taxonomies with spaces or uppercase."""
    findings = []
    for term in terms:
        taxonomy = term["taxonomy"]
        if not taxonomy.strip():
            findings.append(Finding(
                term_label(term), "taxonomy.missing-taxonomy", "error",
                "term %d (%s) has no taxonomy, so fill it in"
                % (term["term_id"], term["name"].strip())))
        elif (taxonomy != taxonomy.strip()
                or taxonomy != taxonomy.lower()
                or " " in taxonomy):
            findings.append(Finding(
                term_label(term), "taxonomy.invalid-taxonomy", "error",
                "term %d (%s) has taxonomy %r, which contains "
                "spaces or uppercase letters, so rewrite it "
                "with lowercase letters, digits, underscores, "
                "and hyphens only"
                % (term["term_id"], term["name"].strip(), taxonomy)))
    return findings


def check_posts(posts, taxonomy_filter, max_tags, max_categories):
    """Flag posts with too many tags, too many categories, or only Uncategorized.

    With a --taxonomy filter, only the matching
    kind runs: post_tag runs the tag check only,
    category runs the category checks only, and
    any other taxonomy runs none.
    """
    findings = []
    problems = []
    run_tags = taxonomy_filter in (None, "post_tag")
    run_categories = taxonomy_filter in (None, "category")
    for post in posts:
        label = "post %d" % post["post_id"]
        if post["title"].strip():
            label += " (%s)" % post["title"].strip()
        if run_tags and len(post["tags"]) > max_tags:
            findings.append(Finding(
                label, "taxonomy.over-tagged-post", "warning",
                "post %d has %d tags, over the --max-tags "
                "limit of %d, so remove tags until it is "
                "under the limit"
                % (post["post_id"], len(post["tags"]), max_tags)))
            problems.append((post, "over-tagged",
                             len(post["tags"]), len(post["categories"])))
        if run_categories and len(post["categories"]) > max_categories:
            findings.append(Finding(
                label, "taxonomy.over-categorized-post", "warning",
                "post %d has %d categories, over the "
                "--max-categories limit of %d, so remove "
                "categories until it is under the limit"
                % (post["post_id"], len(post["categories"]),
                   max_categories)))
            problems.append((post, "over-categorized",
                             len(post["tags"]), len(post["categories"])))
        if run_categories and len(post["categories"]) == 1 and (
                post["categories"][0].strip().lower()
                == RESERVED_SLUG):
            findings.append(Finding(
                label, "taxonomy.uncategorized-only-post", "warning",
                "post %d has Uncategorized as its only "
                "category, so assign it a real category"
                % post["post_id"]))
            problems.append((post, "uncategorized-only",
                             len(post["tags"]), len(post["categories"])))
    return findings, problems


def audit(terms, posts, groups, cycles, terms_by_id,
          taxonomy_filter=None,
          max_tags=DEFAULT_MAX_TAGS,
          max_categories=DEFAULT_MAX_CATEGORIES,
          max_depth=DEFAULT_MAX_DEPTH,
          strict=False, empty_error=False,
          require_descriptions=False):
    """Audit parsed terms and posts and return findings."""
    findings = []
    findings.extend(check_taxonomy_value(terms))
    findings.extend(check_duplicate_slug(terms))
    findings.extend(check_slug_collision(terms))
    findings.extend(check_near_duplicate(groups))
    findings.extend(check_category_tag_collision(terms))
    findings.extend(check_empty_term(terms, empty_error))
    findings.extend(check_single_post_term(terms, strict))
    findings.extend(check_uncategorized_used(terms))
    findings.extend(check_orphan_child(terms, terms_by_id))
    findings.extend(check_self_parent(terms))
    findings.extend(check_parent_cycle(cycles, terms_by_id))
    findings.extend(check_invalid_slug(terms))
    findings.extend(check_whitespace_name(terms))
    findings.extend(check_deep_hierarchy(terms, terms_by_id, max_depth))
    findings.extend(check_missing_description(
        terms, require_descriptions))
    findings.extend(check_reserved_slug(terms))
    post_problems = []
    if posts is not None:
        post_findings, post_problems = check_posts(
            posts, taxonomy_filter, max_tags, max_categories)
        findings.extend(post_findings)
    return findings, post_problems

def summarize(terms, findings, rows_read, groups, cycles, posts,
              post_problems):
    """Return the summary counts for a terms list."""
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings
                   if item.severity == "warning")
    info = sum(1 for item in findings if item.severity == "info")
    by_taxonomy = {}
    order = []
    for term in terms:
        taxonomy = term["taxonomy"] or "(missing)"
        if taxonomy not in by_taxonomy:
            by_taxonomy[taxonomy] = {
                "taxonomy": taxonomy, "terms": 0, "empty": 0,
                "single_post": 0, "total_posts": 0}
            order.append(taxonomy)
        row = by_taxonomy[taxonomy]
        row["terms"] += 1
        if term["count"] == 0:
            row["empty"] += 1
        if term["count"] == 1:
            row["single_post"] += 1
        row["total_posts"] += term["count"]
    counts_table = [by_taxonomy[taxonomy] for taxonomy in order]
    grouped = {}
    group_order = []
    for item in findings:
        key = (item.severity, item.rule)
        if key not in grouped:
            grouped[key] = {"severity": item.severity,
                            "code": item.rule, "count": 0,
                            "fix": FIXES.get(item.rule, ""),
                            "examples": []}
            group_order.append(key)
        entry = grouped[key]
        entry["count"] += 1
        if len(entry["examples"]) < 5:
            entry["examples"].append(item.subject)
    severity_rank = {"error": 0, "warning": 1, "info": 2}
    grouped_list = [grouped[key] for key in group_order]
    grouped_list.sort(key=lambda entry: (
        severity_rank[entry["severity"]], entry["code"]))
    return {
        "terms": len(terms),
        "rows_read": rows_read,
        "findings": len(findings),
        "errors": errors,
        "warnings": warnings,
        "info": info,
        "terms_by_taxonomy": {
            row["taxonomy"]: row["terms"] for row in counts_table},
        "counts_table": counts_table,
        "merge_groups": [{
            "taxonomy": group["taxonomy"],
            "key": group["key"],
            "canonical_term_id": group["canonical"]["term_id"],
            "canonical_name": group["canonical"]["name"].strip(),
            "canonical_slug": group["canonical"]["slug"],
            "canonical_count": group["canonical"]["count"],
            "duplicates": [{
                "term_id": term["term_id"],
                "name": term["name"].strip(),
                "slug": term["slug"],
                "count": term["count"]}
                for term in group["duplicates"]],
            "combined_count": group["combined_count"]}
            for group in groups],
        "empty_terms": [{
            "term_id": term["term_id"],
            "name": term["name"].strip(),
            "slug": term["slug"],
            "taxonomy": term["taxonomy"]}
            for term in terms if term["count"] == 0],
        "orphans_cycles": orphans_cycles_rows(terms, cycles),
        "post_problems": [{
            "post_id": post["post_id"],
            "title": post["title"].strip(),
            "problem": problem,
            "tags": tags,
            "categories": categories}
            for post, problem, tags, categories in post_problems],
        "posts_checked": len(posts) if posts is not None else 0,
        "grouped_findings": grouped_list,
        "findings_detail": [item.as_dict() for item in findings],
        "per_rule": {
            rule: sum(1 for item in findings if item.rule == rule)
            for rule in sorted({item.rule for item in findings})},
    }


def orphans_cycles_rows(terms, cycles):
    """Return the orphan and cycle table rows."""
    rows = []
    terms_by_id = {term["term_id"]: term for term in terms}
    for term in terms:
        parent_id = term["parent_id"]
        if parent_id is None:
            continue
        if parent_id == term["term_id"]:
            rows.append({
                "term_id": term["term_id"],
                "name": term["name"].strip(),
                "problem": "self-parent",
                "detail": "parent_id %d" % parent_id})
        elif parent_id not in terms_by_id:
            rows.append({
                "term_id": term["term_id"],
                "name": term["name"].strip(),
                "problem": "orphan-child",
                "detail": "parent_id %d" % parent_id})
    for cycle in cycles:
        first = terms_by_id[cycle[0]]
        rows.append({
            "term_id": first["term_id"],
            "name": first["name"].strip(),
            "problem": "parent-cycle",
            "detail": " -> ".join(str(term_id) for term_id in cycle)})
    rows.sort(key=lambda row: (row["term_id"], row["problem"]))
    return rows


def render_text(terms, findings, summary, as_of, filename,
                taxonomy_filter, posts_skipped):
    """Render the text report."""
    lines = []
    lines.append("wp-taxonomy-doctor %s" % __version__)
    lines.append("file: %s" % filename)
    if as_of is not None:
        lines.append("as of: %s" % as_of)
    else:
        lines.append("as of: %s"
                     % datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    lines.append("rows read: %d" % summary["rows_read"])
    lines.append("terms: %d" % summary["terms"])
    if taxonomy_filter is not None:
        lines.append("taxonomy filter: %s" % taxonomy_filter)
    by_taxonomy = summary["terms_by_taxonomy"]
    lines.append("terms by taxonomy: %s" % ", ".join(
        "%s %d" % (taxonomy, count)
        for taxonomy, count in by_taxonomy.items()))
    if posts_skipped:
        lines.append("post checks skipped (no posts file)")
    elif summary["posts_checked"] > 0:
        lines.append("posts checked: %d" % summary["posts_checked"])
    lines.append("")
    lines.append("Findings: %(findings)d, errors: %(errors)d, "
                 "warnings: %(warnings)d, info: %(info)d" % summary)
    lines.append("")
    lines.append("Terms by taxonomy:")
    lines.append("%-16s %6s %6s %11s %12s"
                 % ("taxonomy", "terms", "empty", "single-post",
                    "total posts"))
    for row in summary["counts_table"]:
        lines.append("%-16s %6d %6d %11d %12d"
                     % (truncate(row["taxonomy"], 16), row["terms"],
                        row["empty"], row["single_post"],
                        row["total_posts"]))
    lines.append("")
    if summary["merge_groups"]:
        lines.append("Merge groups:")
        for group in summary["merge_groups"]:
            lines.append("canonical: %d %s (%s, %d posts), "
                         "combined %d posts"
                         % (group["canonical_term_id"],
                            group["canonical_name"],
                            group["canonical_slug"],
                            group["canonical_count"],
                            group["combined_count"]))
            lines.append("  duplicates: %s" % "; ".join(
                "%d %s (%s, %d)" % (
                    item["term_id"], item["name"], item["slug"],
                    item["count"])
                for item in group["duplicates"]))
        lines.append("")
    if summary["empty_terms"]:
        lines.append("Empty terms:")
        lines.append("%-8s %-28s %-20s %-16s"
                     % ("term_id", "name", "slug", "taxonomy"))
        for term in summary["empty_terms"]:
            lines.append("%-8d %-28s %-20s %-16s"
                         % (term["term_id"],
                            truncate(term["name"], 28),
                            truncate(term["slug"], 20),
                            truncate(term["taxonomy"], 16)))
        lines.append("")
    if summary["orphans_cycles"]:
        lines.append("Orphan and cycle terms:")
        lines.append("%-8s %-28s %-14s %s"
                     % ("term_id", "name", "problem", "parent_id/cycle"))
        for row in summary["orphans_cycles"]:
            lines.append("%-8d %-28s %-14s %s"
                         % (row["term_id"], truncate(row["name"], 28),
                            row["problem"], row["detail"]))
        lines.append("")
    if summary["post_problems"]:
        lines.append("Posts with problems:")
        lines.append("%-8s %-32s %-18s %5s %10s"
                     % ("post_id", "title", "problem", "tags",
                        "categories"))
        for row in summary["post_problems"]:
            lines.append("%-8d %-32s %-18s %5d %10d"
                         % (row["post_id"],
                            truncate(row["title"] or "(no title)", 32),
                            row["problem"], row["tags"],
                            row["categories"]))
        lines.append("")
    if summary["grouped_findings"]:
        lines.append("Findings:")
        for entry in summary["grouped_findings"]:
            lines.append("%s %s: %d finding(s). Fix: %s"
                         % (entry["severity"].upper(), entry["code"],
                            entry["count"], entry["fix"]))
            for example in entry["examples"]:
                lines.append("  e.g. %s" % example)
    else:
        lines.append("All terms clean.")
    return "\n".join(lines) + "\n"


def render_json(terms, findings, summary, as_of, filename,
                taxonomy_filter, posts_skipped):
    """Render the JSON report."""
    report = {
        "name": "wp-taxonomy-doctor",
        "version": __version__,
        "file": filename,
        "as_of": as_of,
        "taxonomy_filter": taxonomy_filter,
        "posts_skipped": posts_skipped,
    }
    report.update(summary)
    return json.dumps(report, indent=2) + "\n"


def build_parser():
    """Build the command line parser."""
    parser = argparse.ArgumentParser(
        prog="wp-taxonomy-doctor",
        description="Audit a WordPress terms CSV export for "
                    "duplicate slugs, slug collisions, "
                    "near-duplicate names, category-tag "
                    "collisions, empty terms, single-post "
                    "terms, Uncategorized in use, orphaned "
                    "children, self-parent terms, parent "
                    "cycles, invalid slugs, whitespace names, "
                    "deep hierarchies, missing descriptions, "
                    "and reserved slugs, plus post checks with "
                    "--posts.")
    parser.add_argument("csv_file",
                        help="WordPress terms CSV to audit")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on "
                        "warnings, and escalate single-post "
                        "terms to warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    parser.add_argument("--as-of", default=None,
                        help="date to show in the report header, "
                        "for example 2026-12-10; changes no "
                        "check")
    parser.add_argument("--posts", default=None,
                        help="optional posts CSV (post_id, "
                        "post_title, categories, tags) enabling "
                        "the over-tagged, over-categorized, and "
                        "uncategorized-only post checks")
    parser.add_argument("--taxonomy", default=None,
                        help="audit only one taxonomy, for "
                        "example post_tag (default: all)")
    parser.add_argument("--max-tags",
                        type=parse_positive_int_arg,
                        default=DEFAULT_MAX_TAGS,
                        help="tags per post above which a post "
                        "counts as over-tagged (default: 10)")
    parser.add_argument("--max-categories",
                        type=parse_positive_int_arg,
                        default=DEFAULT_MAX_CATEGORIES,
                        help="categories per post above which a "
                        "post counts as over-categorized "
                        "(default: 3)")
    parser.add_argument("--max-depth",
                        type=parse_nonneg_int_arg,
                        default=DEFAULT_MAX_DEPTH,
                        help="depth in edges from top-level above "
                        "which a term counts as too deep "
                        "(default: 3)")
    parser.add_argument("--empty-error", action="store_true",
                        help="escalate empty terms to errors")
    parser.add_argument("--require-descriptions",
                        action="store_true",
                        help="escalate missing category "
                        "descriptions to warnings")
    parser.add_argument("--merge-suggest", action="store_true",
                        default=True,
                        help="print the merge groups table "
                        "(default: on)")
    parser.add_argument("--no-merge-suggest", action="store_true",
                        help="hide the merge groups table")
    return parser


def open_input(path):
    """Open a CSV input file."""
    try:
        return open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError("cannot read %s: %s" % (path, exc))


def main(argv=None):
    """Run the CLI and return the exit code."""
    args = build_parser().parse_args(argv)
    merge_suggest = args.merge_suggest and not args.no_merge_suggest
    try:
        handle = open_input(args.csv_file)
        try:
            terms, findings, rows_read = parse_terms(handle)
        finally:
            handle.close()
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    posts = None
    posts_skipped = args.posts is None
    if args.posts is not None:
        try:
            handle = open_input(args.posts)
            try:
                posts, post_findings = parse_posts(handle)
            finally:
                handle.close()
        except ValueError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
        findings.extend(post_findings)
    if args.taxonomy is not None:
        kept_ids = {term["term_id"] for term in terms
                    if term["taxonomy"] == args.taxonomy}
        terms = [term for term in terms
                 if term["taxonomy"] == args.taxonomy]
        # Drop parse-time findings that belong to a
        # term the filter removed. Row-level findings
        # carry no term id and stay, since a skipped
        # row has no taxonomy to filter on.
        findings = [item for item in findings
                    if item.term_id is None
                    or item.term_id in kept_ids]
    terms_by_id = {}
    for term in terms:
        if term["term_id"] not in terms_by_id:
            terms_by_id[term["term_id"]] = term
    groups = merge_groups(terms)
    cycles = find_cycles(terms_by_id)
    audit_findings, post_problems = audit(
        terms, posts, groups, cycles, terms_by_id,
        taxonomy_filter=args.taxonomy,
        max_tags=args.max_tags,
        max_categories=args.max_categories,
        max_depth=args.max_depth,
        strict=args.strict,
        empty_error=args.empty_error,
        require_descriptions=args.require_descriptions)
    findings.extend(audit_findings)
    summary = summarize(terms, findings, rows_read, groups, cycles,
                        posts, post_problems)
    if not merge_suggest:
        summary["merge_groups"] = []
    if args.json:
        report = render_json(terms, findings, summary, args.as_of,
                             args.csv_file, args.taxonomy,
                             posts_skipped)
    else:
        report = render_text(terms, findings, summary, args.as_of,
                             args.csv_file, args.taxonomy,
                             posts_skipped)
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
