"""WordPress redirect mapping audit CLI.

Reads a WordPress redirects CSV mapping (source, target, status),
the format exported by the Redirection plugin and most redirect
managers, and audits it for the mistakes that waste crawl budget,
break link equity, and strand visitors: redirect chains, loops,
self-redirects, duplicate sources, redirects to the homepage,
redirects to a deleted target, mixed http and https hops, and 302s
used where a 301 belongs.

The audit is a graph traversal over the mapping only. It makes no
network calls, so a target that returns 404 can only be known from
a list you supply with --gone-file: one deleted URL or path per
line, from a crawl, a sitemap diff, or the Redirection 404 log.

Each problem is a finding with a source, a rule name, a severity
(error or warning), and a message. Errors are the ones that break
visitors or search; warnings are hygiene issues worth fixing.
--check exits 1 when any error is found, and --strict also fails
on warnings.

Zero dependencies, Python 3.10 or newer, standard library only.

Usage:
    python3 wp_redirect_doctor.py examples/redirects.csv --gone-file examples/gone.txt
    python3 wp_redirect_doctor.py redirects.csv --json --check
"""

import argparse
import csv
import sys
from urllib.parse import urlsplit

__version__ = "1.0.0"

VALID_STATUSES = (301, 302, 307, 308)
TEMPORARY_STATUSES = (302, 307)


class Finding:
    """One audit finding for one redirect source."""

    def __init__(self, source, rule, severity, message):
        self.source = source
        self.rule = rule
        self.severity = severity
        self.message = message

    def as_dict(self):
        """Return the finding as a plain dict."""
        return {"source": self.source, "rule": self.rule,
                "severity": self.severity, "message": self.message}

    def __str__(self):
        return "%s [%s] %s: %s" % (self.severity.upper(), self.rule,
                                   self.source, self.message)


def normalize_path(path, query):
    """Lowercase a path, strip trailing slashes, keep the query.

    Redirect matching in WordPress is case-insensitive by default,
    so /Old-Page and /old-page are the same node in the graph.
    """
    cleaned = path.lower()
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip("/")
    if not cleaned:
        cleaned = "/"
    if query:
        cleaned += "?" + query
    return cleaned


def normalize_url(value):
    """Normalize a source or target to a (key, scheme, path) tuple.

    The key identifies the page inside one site's mapping: the
    lowercased path plus query, with trailing slashes stripped. A
    bare path and a full URL to the same page share a key, so
    chains work across both spellings. The host is not part of
    the key, because the mapping belongs to one site.
    Raises ValueError on anything that is not an absolute path
    starting with / or a full http(s) URL.
    """
    text = str(value).strip()
    if not text:
        raise ValueError("URL is empty")
    if any(ch.isspace() for ch in text):
        raise ValueError("URL %r contains whitespace" % value)
    if text.startswith("//"):
        raise ValueError(
            "URL %r has no scheme; use a full http(s) URL or a path "
            "starting with /" % value)
    if "://" in text:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            raise ValueError(
                "URL %r uses scheme %r, only http and https are "
                "supported" % (value, parts.scheme))
        if not parts.hostname:
            raise ValueError("URL %r has no host" % value)
        path = parts.path or "/"
        return normalize_path(path, parts.query), scheme, path
    if text.startswith("/"):
        parts = urlsplit(text)
        return (normalize_path(parts.path or "/", parts.query),
                None, parts.path or "/")
    raise ValueError(
        "URL %r is neither a path starting with / nor a full "
        "http(s) URL" % value)


def audit_row(row, seen_sources):
    """Audit one CSV row. Returns (entry, findings).

    entry holds the parsed source and target plus the original
    strings, for the chain walk in audit(). Direct checks that
    need no other row live here: missing and invalid values,
    self-redirects, duplicate sources, mixed schemes, temporary
    redirects, and homepage targets.
    """
    findings = []
    source_raw = str(row.get("source") or "").strip()
    target_raw = str(row.get("target") or "").strip()
    entry = {"source": source_raw, "target": target_raw,
             "source_key": None, "target_key": None,
             "source_scheme": None, "target_scheme": None,
             "source_path": None, "target_path": None,
             "status": None}
    display = source_raw if source_raw else "(missing source)"

    if not source_raw:
        findings.append(Finding(display, "missing-source", "error",
                                "redirect source is empty"))
    else:
        try:
            key, scheme, path = normalize_url(source_raw)
            entry["source_key"] = key
            entry["source_scheme"] = scheme
            entry["source_path"] = path
        except ValueError as exc:
            findings.append(Finding(display, "invalid-url", "error",
                                    "source: %s" % exc))
    if not target_raw:
        findings.append(Finding(display, "missing-target", "error",
                                "redirect target is empty"))
    else:
        try:
            key, scheme, path = normalize_url(target_raw)
            entry["target_key"] = key
            entry["target_scheme"] = scheme
            entry["target_path"] = path
        except ValueError as exc:
            findings.append(Finding(display, "invalid-url", "error",
                                    "target: %s" % exc))

    if entry["source_key"] is not None:
        if entry["source_key"] in seen_sources:
            findings.append(Finding(
                display, "duplicate-source", "error",
                "source duplicates %s (sources match "
                "case-insensitively)"
                % seen_sources[entry["source_key"]]))
        else:
            seen_sources[entry["source_key"]] = source_raw

    if entry["source_key"] is not None \
            and entry["target_key"] is not None:
        if entry["source_key"] == entry["target_key"]:
            findings.append(Finding(display, "self-redirect", "error",
                                    "source redirects to itself"))
        if entry["source_scheme"] and entry["target_scheme"] \
                and entry["source_scheme"] != entry["target_scheme"]:
            findings.append(Finding(
                display, "mixed-scheme", "error",
                "redirect goes from %s to %s; keep every hop on "
                "https" % (entry["source_scheme"],
                           entry["target_scheme"])))
        if entry["target_key"].split("?")[0] == "/":
            findings.append(Finding(
                display, "redirect-to-homepage", "warning",
                "target %s is the homepage, so the old page's "
                "value is lost" % target_raw))

    status_raw = str(row.get("status") or "").strip()
    if not status_raw:
        findings.append(Finding(
            display, "missing-status", "error",
            "redirect status is empty; use 301 for a permanent "
            "move"))
    else:
        try:
            status = int(status_raw)
        except ValueError:
            status = None
        if status is None or status not in VALID_STATUSES:
            findings.append(Finding(
                display, "invalid-status", "error",
                "status %r is not one of %s"
                % (status_raw,
                   ", ".join(str(s) for s in VALID_STATUSES))))
        else:
            entry["status"] = status
            if status in TEMPORARY_STATUSES:
                findings.append(Finding(
                    display, "temporary-redirect", "warning",
                    "status %d is temporary; use 301 if this move "
                    "is permanent" % status))
    return entry, findings


def walk_chain(start_index, entries, mapping, gone_keys):
    """Follow one source through the mapping.

    Returns chain findings for the starting entry: a redirect-loop
    error when the walk revisits a page, a redirect-chain warning
    for 2 or 3 hops, a long-redirect-chain error for 4 or more,
    and a redirect-to-gone-target error when the chain ends at a
    deleted target.
    """
    findings = []
    start = entries[start_index]
    display = start["source"]
    visited = [start["source_key"]]
    chain = [start["source"]]
    current_key = start["source_key"]
    hops = 0
    final_key = None
    looped = False
    while True:
        current_index = mapping[current_key]
        target_key = entries[current_index]["target_key"]
        target_display = entries[current_index]["target"]
        hops += 1
        if target_key in visited:
            looped = True
            chain.append(entries[mapping[target_key]]["source"])
            break
        chain.append(target_display)
        if target_key not in mapping:
            final_key = target_key
            break
        visited.append(target_key)
        current_key = target_key
        if hops > len(mapping) + 1:
            looped = True
            break
    if looped:
        if hops == 1:
            # A self-redirect: already flagged by audit_row.
            return findings
        findings.append(Finding(
            display, "redirect-loop", "error",
            "redirect chain loops: %s" % " -> ".join(chain)))
        return findings
    if hops >= 4:
        findings.append(Finding(
            display, "long-redirect-chain", "error",
            "redirect chain has %d hops, Google advises at most 3: "
            "%s" % (hops, " -> ".join(chain))))
    elif hops >= 2:
        findings.append(Finding(
            display, "redirect-chain", "warning",
            "redirect chain has %d hops: %s"
            % (hops, " -> ".join(chain))))
    if hops >= 2 and final_key in gone_keys:
        findings.append(Finding(
            display, "redirect-to-gone-target", "error",
            "chain ends at %s, which is on the deleted list"
            % chain[-1]))
    return findings


def audit(rows, gone_keys=None):
    """Audit all CSV rows. Returns (findings, redirects_seen)."""
    gone_keys = gone_keys or set()
    entries = []
    seen_sources = {}
    for row in rows:
        entry, row_findings = audit_row(row, seen_sources)
        entry["findings"] = row_findings
        entries.append(entry)
    mapping = {}
    for index, entry in enumerate(entries):
        if entry["source_key"] is None \
                or entry["target_key"] is None:
            continue
        if entry["source_key"] not in mapping:
            mapping[entry["source_key"]] = index
    for entry in entries:
        if entry["target_key"] is None:
            continue
        if entry["target_key"] in mapping:
            continue
        if entry["target_key"] in gone_keys:
            entry["findings"].append(Finding(
                entry["source"] or "(missing source)",
                "redirect-to-gone-target", "error",
                "target %s is on the deleted list"
                % entry["target"]))
    for key in mapping:
        chain_findings = walk_chain(mapping[key], entries, mapping,
                                    gone_keys)
        entries[mapping[key]]["findings"].extend(chain_findings)
    findings = []
    for entry in entries:
        findings.extend(entry["findings"])
    return findings, len(entries)


def summarize(findings, redirects_seen):
    """Count findings by severity."""
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = sum(1 for f in findings if f.severity == "warning")
    return {"redirects": redirects_seen, "findings": len(findings),
            "errors": errors, "warnings": warnings}


def format_text(findings, summary):
    """Render findings and the summary as text."""
    lines = [str(f) for f in findings]
    lines.append("")
    lines.append("Redirects: %d, findings: %d, errors: %d, warnings: %d"
                 % (summary["redirects"], summary["findings"],
                    summary["errors"], summary["warnings"]))
    if summary["errors"] == 0 and summary["warnings"] == 0:
        lines.append("All redirects clean.")
    return "\n".join(lines) + "\n"


def read_csv(path):
    """Read a redirects CSV export. Returns a list of row dicts."""
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError("%s has no header row" % path)
        return list(reader)


def read_gone_file(path):
    """Read a --gone-file list. Returns a set of normalized keys.

    One URL or path per line; blank lines and lines starting with
    # are ignored. A line that is not a valid URL or path is
    reported on stderr and skipped.
    """
    keys = set()
    with open(path, encoding="utf-8-sig") as handle:
        for line in handle:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            try:
                key, _scheme, _path = normalize_url(text)
            except ValueError as exc:
                print("WARNING: skipping bad line in %s: %s"
                      % (path, exc), file=sys.stderr)
                continue
            keys.add(key)
    return keys


def parse_args(argv):
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Audit a WordPress redirects CSV mapping.")
    parser.add_argument("input", help="redirects CSV mapping file")
    parser.add_argument("--gone-file", default=None,
                        help="file listing deleted URLs or paths, "
                        "one per line, to check targets against")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of text")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if any error is found")
    parser.add_argument("--strict", action="store_true",
                        help="with --check, also exit 1 on warnings")
    parser.add_argument("--out", default=None,
                        help="write the report to a file")
    return parser.parse_args(argv)


def main(argv=None):
    """Entry point."""
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        rows = read_csv(args.input)
    except OSError as exc:
        print("ERROR: cannot read %s: %s" % (args.input, exc),
              file=sys.stderr)
        return 2
    except ValueError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    gone_keys = set()
    if args.gone_file:
        try:
            gone_keys = read_gone_file(args.gone_file)
        except OSError as exc:
            print("ERROR: cannot read %s: %s" % (args.gone_file, exc),
                  file=sys.stderr)
            return 2
    findings, redirects_seen = audit(rows, gone_keys)
    summary = summarize(findings, redirects_seen)
    if args.json:
        import json
        text = json.dumps(
            {"summary": summary,
             "findings": [f.as_dict() for f in findings]},
            indent=2)
    else:
        text = format_text(findings, summary)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as exc:
            print("ERROR: cannot write %s: %s" % (args.out, exc),
                  file=sys.stderr)
            return 2
    else:
        sys.stdout.write(text)
    if args.check and (summary["errors"]
                       or (args.strict and summary["warnings"])):
        return 1
    return 0


def main_entry():
    """Console script entry point."""
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
