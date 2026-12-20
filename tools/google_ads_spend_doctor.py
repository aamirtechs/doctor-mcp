#!/usr/bin/env python3
"""Offline auditor for a Google Ads CSV export.

Zero dependencies, Python 3.9 or newer, standard library only.
Reads a search terms, keyword or campaign export (one row per
search term, keyword or campaign) and reports where the spend
went with nothing back: zero-conversion rows ranked by wasted
cost, cost per conversion far above the account median,
duplicate keywords competing with themselves, broad match
eating the waste budget, low quality scores with real spend,
paused rows still showing cost, device or location segments
with spend and no conversions, and export or tracking errors
such as clicks with no impressions or conversions with no
clicks. It also builds a suggested negative keyword list from
zero-conversion search terms. No account access, no API key,
no network: ad data never leaves the file.

Google Ads UI exports often start with a title row and a date
range row above the real header, and end with a Total row.
Both are detected, skipped and counted in the report, never
silently folded into the numbers.
"""
import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

VERSION = "1.0.0"

# canonical field -> accepted header spellings, after header
# normalisation (lowercase, underscores and dots removed,
# parenthetical currency or unit notes stripped). Covers the
# Google Ads UI export spellings and snake_case API-style ones.
FIELD_HEADERS = {
    "campaign": ["campaign", "campaign name"],
    "ad_group": ["ad group", "adgroup", "ad group name"],
    "keyword": ["keyword", "keyword text"],
    "search_term": ["search term", "search terms",
                    "matched search term"],
    "match_type": ["match type", "keyword match type",
                   "keyword type", "criterion type", "type"],
    "impressions": ["impressions", "impr", "impression"],
    "clicks": ["clicks", "click"],
    "cost": ["cost", "spend", "amount spent"],
    "conversions": ["conversions", "conv", "conversion"],
    "conversion_value": ["conversion value", "conv value",
                         "conversions value", "revenue"],
    "ctr": ["ctr", "click through rate"],
    "avg_cpc": ["avg cpc", "average cpc", "cpc"],
    "quality_score": ["quality score", "qual score", "qs"],
    "status": ["status", "keyword status", "campaign status",
               "ad group status", "search term status"],
    "device": ["device"],
    "location": ["location", "geographic location",
                 "country", "region"],
}
REQUIRED_FIELDS = ["clicks", "cost", "conversions"]

KNOWN_MATCH_TYPES = {"broad", "phrase", "exact"}
INACTIVE_STATUSES = {
    "paused", "removed", "disabled", "ended", "inactive",
    "campaign paused", "ad group paused", "keyword paused",
}
TOTAL_RE = re.compile(r"^total\b", re.IGNORECASE)
CURRENCY_CHARS = "$€£¥₹"


class UsageError(Exception):
    pass


def normalize_header(cell):
    text = (cell or "").strip().lower()
    text = re.sub(r"\([^)]*\)", " ", text)
    text = text.replace("_", " ").replace(".", " ")
    return re.sub(r"\s+", " ", text).strip()


def parse_number(raw):
    """Return (Decimal or None, is_error).

    Accepts currency symbols, thousands separators, spaces,
    accounting parentheses for negatives and a leading < or >
    bound marker (Google writes values such as < 10 in some
    reports; the bound is used as the value). Blank, "-" and
    "--" mean no data and return None with no error.
    """
    text = (raw or "").strip()
    if text in ("", "-", "--"):
        return None, False
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1].strip()
    text = text.lstrip("<>").strip()
    for ch in CURRENCY_CHARS:
        text = text.replace(ch, "")
    text = text.replace(",", "").replace(" ", "")
    if text.endswith("%"):
        text = text[:-1]
    try:
        return Decimal(text), False
    except InvalidOperation:
        return None, True


def parse_ctr(raw):
    """Return CTR in percent points, or (None, is_error).

    "5.00%" and "5" both mean 5 percent. A bare value below 1
    such as 0.05 is read as a decimal fraction, so 5 percent.
    Exactly 1 is read as 1 percent, not 100 percent.
    """
    text = (raw or "").strip()
    if text in ("", "-", "--"):
        return None, False
    has_percent = text.endswith("%")
    value, err = parse_number(text)
    if err or value is None:
        return None, err
    if not has_percent and Decimal(0) < value < 1:
        value = value * 100
    return value, False


def fmt_money(value):
    if value is None:
        return ""
    return format(Decimal(value).quantize(Decimal("0.01")), "f")


def fmt_num(value, places="0.01"):
    if value is None:
        return ""
    return format(Decimal(value).quantize(Decimal(places)), "f")


def fmt_count(value):
    if value is None:
        return ""
    value = Decimal(value)
    if value == value.to_integral_value():
        return format(value.quantize(Decimal("1")), "f")
    return format(value.normalize(), "f")


def median(values):
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


class Finding:
    def __init__(self, severity, code, row, label, message, fix):
        self.severity = severity
        self.code = code
        self.row = row
        self.label = label
        self.message = message
        self.fix = fix

    def as_dict(self):
        return {"severity": self.severity, "code": self.code,
                "row": self.row, "label": self.label,
                "message": self.message, "fix": self.fix}


def row_label(row):
    for field in ("search_term", "keyword", "campaign",
                  "ad_group"):
        value = (row.get(field) or "").strip()
        if value:
            return value
    return "(row %d)" % row["_row"]


def normalize_term(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def canonical_match_type(raw):
    text = normalize_term(raw)
    text = text.replace(" match", "").strip()
    if text in KNOWN_MATCH_TYPES:
        return text
    return None


def editor_keyword(raw):
    """Decode Editor keyword notation after CSV quoting has been removed."""
    text = raw.strip()
    for left, right, match in (("[", "]", "exact"), ('"', '"', "phrase")):
        if text.startswith(left) and text.endswith(right):
            term = text[1:-1].strip()
            return (term, match) if term else (raw, "")
    if not text or text.startswith(("[", '"', "-")) or text.endswith(("]", '"')):
        return raw, ""
    return text, "broad"


def prepare(rows):
    """Parse every numeric field once per row, in place."""
    for r in rows:
        for field in ("impressions", "clicks", "cost",
                      "conversions", "conversion_value",
                      "avg_cpc", "quality_score"):
            value, err = parse_number(r.get(field))
            r["_" + field] = value
            r["_" + field + "_err"] = err
        ctr, ctr_err = parse_ctr(r.get("ctr"))
        r["_ctr"] = ctr
        r["_ctr_err"] = ctr_err
        r["_match_type"] = canonical_match_type(
            r.get("match_type"))
        # Blank or "--" metrics count as zero for sums and
        # checks; the raw None is kept for missing-cost style
        # warnings.
        for field in ("impressions", "clicks", "cost",
                      "conversions", "conversion_value"):
            if r["_" + field] is None:
                r["_" + field + "_z"] = Decimal(0)
            else:
                r["_" + field + "_z"] = r["_" + field]


def negative_candidates(rows, min_waste):
    """Zero-conversion search terms (keyword rows when the file
    has no search term column) at or above the cost threshold,
    deduplicated by term with cost and clicks summed."""
    has_search_terms = any(
        (r.get("search_term") or "").strip() for r in rows)
    field = "search_term" if has_search_terms else "keyword"
    grouped = {}
    for r in rows:
        term = (r.get(field) or "").strip()
        if not term or r["_conversions_z"] > 0:
            continue
        key = normalize_term(term)
        entry = grouped.setdefault(key, {
            "term": term, "cost": Decimal(0),
            "clicks": Decimal(0), "impressions": Decimal(0),
            "campaigns": set(), "ad_groups": set()})
        entry["cost"] += r["_cost_z"]
        entry["clicks"] += r["_clicks_z"]
        entry["impressions"] += r["_impressions_z"]
        if (r.get("campaign") or "").strip():
            entry["campaigns"].add(r["campaign"].strip())
        if (r.get("ad_group") or "").strip():
            entry["ad_groups"].add(r["ad_group"].strip())
    result = [e for e in grouped.values()
              if e["cost"] >= min_waste]
    result.sort(key=lambda e: (-e["cost"], e["term"].lower()))
    return result


def audit(rows, opts=None):
    """rows: list of dicts keyed by canonical field, with _row.

    Returns findings. Also prepares rows in place so
    summarize() can reuse the parsed values.
    """
    opts = dict(opts or {})
    opts.setdefault("min_waste", Decimal("50"))
    opts.setdefault("min_clicks", 10)
    opts.setdefault("target_cpa", None)
    for field in ("campaign", "ad_group", "keyword",
                  "search_term", "match_type", "status",
                  "device", "location", "quality_score",
                  "ctr", "avg_cpc", "conversion_value",
                  "impressions"):
        opts.setdefault("has_" + field + "_column", True)
    min_waste = opts["min_waste"]
    min_clicks = Decimal(opts["min_clicks"])
    findings = []

    def add(sev, code, row, label, msg, fix):
        findings.append(Finding(sev, code, row, label, msg, fix))

    prepare(rows)
    total_cost = sum((r["_cost_z"] for r in rows), Decimal(0))
    zero_conv = [r for r in rows if r["_conversions_z"] == 0
                 and r["_cost_z"] > 0]
    zero_conv_cost = sum((r["_cost_z"] for r in zero_conv),
                         Decimal(0))

    # Median cost per conversion across converting rows, the
    # yardstick for the high CPA check when no target is set.
    cpas = [r["_cost_z"] / r["_conversions_z"] for r in rows
            if r["_conversions_z"] > 0 and r["_cost_z"] > 0]
    median_cpa = median(cpas)
    if opts["target_cpa"] is not None:
        cpa_threshold = opts["target_cpa"]
        cpa_basis = "the --target-cpa of %s" % fmt_money(
            cpa_threshold)
    elif median_cpa is not None and len(cpas) >= 3:
        cpa_threshold = median_cpa * 2
        cpa_basis = ("twice the account median cost per "
                     "conversion of %s" % fmt_money(median_cpa))
    else:
        cpa_threshold = None
        cpa_basis = ""

    for r in rows:
        row = r["_row"]
        label = row_label(r)
        impr = r["_impressions_z"]
        clicks = r["_clicks_z"]
        cost = r["_cost_z"]
        conv = r["_conversions_z"]
        conv_value = r["_conversion_value_z"]

        if r.get("_extra_cells"):
            add("error", "bad_row", row, label,
                "Row has %d more cell(s) than the header; an "
                "unquoted comma has shifted the columns"
                % r["_extra_cells"],
                "Quote fields that contain commas, for example "
                "a location name, and re-export.")

        for field in ("impressions", "clicks", "cost",
                      "conversions", "conversion_value",
                      "ctr", "avg_cpc", "quality_score"):
            if r.get("_" + field + "_err"):
                add("error", "invalid_number", row, label,
                    "%s value %r is not a number this tool can "
                    "read" % (field.replace("_", " "),
                              (r.get(field) or "").strip()),
                    "Export plain numbers. Currency symbols "
                    "and thousands separators are fine, text "
                    "is not.")

        if r["_cost"] is None and not r["_cost_err"]:
            add("warning", "missing_cost", row, label,
                "Cost is blank, so this row is counted as "
                "zero spend",
                "Write 0 for a genuinely free row; a blank "
                "cost hides whether money was spent.")

        for field in ("impressions", "clicks", "cost",
                      "conversions"):
            value = r["_" + field]
            if value is not None and value < 0:
                add("error", "negative_value", row, label,
                    "%s is negative (%s), which a Google Ads "
                    "export should never contain"
                    % (field, fmt_num(value)),
                    "Check for a sign flip or a refund row "
                    "merged into the export.")

        if cost > 0 and not any(
                (r.get(f) or "").strip() for f in
                ("search_term", "keyword", "campaign")):
            add("warning", "missing_label", row, label,
                "Row spent %s but has no search term, keyword "
                "or campaign name" % fmt_money(cost),
                "Without a label the spend cannot be traced "
                "back to anything in the account.")

        # Export and tracking integrity.
        if clicks > 0 and impr == 0 and \
                opts["has_impressions_column"]:
            add("error", "clicks_without_impressions", row,
                label,
                "%s clicks with zero impressions"
                % fmt_count(clicks),
                "Clicks cannot happen without impressions. "
                "The export is corrupt, or impressions were "
                "filtered out of one column and not the other.")
        elif clicks > impr > 0:
            add("error", "clicks_exceed_impressions", row,
                label,
                "%s clicks on %s impressions is a CTR over "
                "100 percent" % (fmt_count(clicks),
                                 fmt_count(impr)),
                "Check the date range and segment settings; "
                "the columns are not describing the same "
                "traffic.")
        if r["_ctr"] is not None and r["_ctr"] > 100:
            add("error", "ctr_over_100", row, label,
                "CTR is %s percent, which is impossible"
                % fmt_num(r["_ctr"]),
                "The CTR column is corrupt or was pasted "
                "from another report. Re-export before "
                "trusting any rate in this file.")
        elif (r["_ctr"] is not None and impr > 0
              and clicks <= impr):
            computed = clicks * 100 / impr
            if abs(r["_ctr"] - computed) > Decimal("0.5"):
                add("warning", "ctr_mismatch", row, label,
                    "CTR says %s percent but %s clicks on %s "
                    "impressions is %s percent"
                    % (fmt_num(r["_ctr"]), fmt_count(clicks),
                       fmt_count(impr), fmt_num(computed)),
                    "One of the three columns came from a "
                    "different date range or segment.")
        if cost > 0 and clicks == 0:
            add("error", "cost_without_clicks", row, label,
                "Cost %s with zero clicks" % fmt_money(cost),
                "Search spend needs clicks. Check for view "
                "through or impression based billing mixed "
                "into a search export, or a shifted column.")
        if conv > 0 and clicks == 0:
            add("error", "conversions_without_clicks", row,
                label,
                "%s conversions with zero clicks"
                % fmt_count(conv),
                "A conversion with no click usually means "
                "broken or double fired tracking, or an "
                "imported offline conversion attributed to "
                "the wrong row.")
        if conv_value > 0 and conv == 0 and \
                opts["has_conversion_value_column"]:
            add("warning",
                "conversion_value_without_conversions", row,
                label,
                "Conversion value %s with zero conversions"
                % fmt_money(conv_value),
                "Value with no conversion count means the "
                "value and count columns use different "
                "attribution settings, or value is being "
                "sent without the conversion event.")
        if (r["_avg_cpc"] is not None and clicks > 0
                and cost > 0):
            computed_cpc = cost / clicks
            tolerance = max(Decimal("0.02"),
                            computed_cpc * Decimal("0.05"))
            if abs(r["_avg_cpc"] - computed_cpc) > tolerance:
                add("warning", "avg_cpc_mismatch", row, label,
                    "Avg. CPC says %s but cost %s over %s "
                    "clicks is %s"
                    % (fmt_money(r["_avg_cpc"]),
                       fmt_money(cost), fmt_count(clicks),
                       fmt_money(computed_cpc)),
                    "One of the columns came from a different "
                    "date range or segment.")

        # The headline waste check. Fractional conversions
        # from data driven attribution are real conversions
        # and never count as zero here.
        if (conv == 0 and cost >= min_waste
                and clicks >= min_clicks):
            share = (cost * 100 / total_cost
                     if total_cost > 0 else Decimal(0))
            add("error", "zero_conversion_spend", row, label,
                "Spent %s on %s clicks with zero conversions "
                "(%s percent of account spend in this file)"
                % (fmt_money(cost), fmt_count(clicks),
                   fmt_num(share)),
                "Pause it, cut the bid, or add it as a "
                "negative keyword if the intent is wrong. "
                "Check the landing page and conversion "
                "tracking before spending more.")

        if (cpa_threshold is not None and conv > 0
                and cost > 0):
            cpa = cost / conv
            if cpa > cpa_threshold:
                add("warning", "high_cost_per_conversion",
                    row, label,
                    "Cost per conversion %s is above %s "
                    "(threshold %s)"
                    % (fmt_money(cpa), cpa_basis,
                       fmt_money(cpa_threshold)),
                    "Tighten match type, add negatives, or "
                    "lower the bid. If the conversion value "
                    "justifies it, set --target-cpa so the "
                    "check uses your number.")

        if opts["has_match_type_column"]:
            raw_match = (r.get("match_type") or "").strip()
            if raw_match and r["_match_type"] is None:
                add("warning", "unknown_match_type", row, label,
                    "Match type %r is not broad, phrase or "
                    "exact" % raw_match,
                    "Check for a renamed or mistyped match "
                    "type before trusting match type splits.")

        if opts["has_quality_score_column"]:
            qs = r["_quality_score"]
            if qs is not None and qs != 0:
                if qs < 1 or qs > 10:
                    add("error", "quality_score_out_of_range",
                        row, label,
                        "Quality score %s is outside the 1 to "
                        "10 range" % fmt_count(qs),
                        "The column is not a quality score, or "
                        "it was scaled in a spreadsheet.")
                elif qs <= 4 and cost >= min_waste:
                    add("warning", "low_quality_score", row,
                        label,
                        "Quality score %s with %s of spend"
                        % (fmt_count(qs), fmt_money(cost)),
                        "Low quality score means expensive "
                        "clicks for weak relevance. Split the "
                        "ad group, match the ad copy to the "
                        "keyword, or pause it.")

        if opts["has_status_column"]:
            status = normalize_term(r.get("status"))
            if status in INACTIVE_STATUSES and cost > 0:
                add("warning", "paused_with_cost", row, label,
                    "Status is %s but the row still shows %s "
                    "of cost in this period"
                    % (status, fmt_money(cost)),
                    "Either it was paused part way through "
                    "the period, or something is still "
                    "spending under a paused parent. Check "
                    "the change history.")

    # Duplicate keyword plus match type across ad groups:
    # the account bidding against itself.
    if opts["has_keyword_column"] and \
            opts["has_ad_group_column"]:
        groups = defaultdict(list)
        for r in rows:
            keyword = normalize_term(r.get("keyword"))
            if keyword and r["_match_type"]:
                groups[(keyword, r["_match_type"])].append(r)
        for (keyword, match), members in sorted(groups.items()):
            ad_groups = sorted({
                (m.get("ad_group") or "").strip()
                for m in members
                if (m.get("ad_group") or "").strip()})
            if len(ad_groups) > 1:
                first = members[0]
                add("warning", "duplicate_keyword",
                    first["_row"], row_label(first),
                    "Keyword %r (%s) runs in %d ad groups: %s. "
                    "The account competes with itself and "
                    "splits its own history"
                    % (keyword, match, len(ad_groups),
                       ", ".join(ad_groups)),
                    "Keep the copy in the ad group with the "
                    "best conversion history and pause the "
                    "rest, or split by intent with negatives "
                    "between the ad groups.")

    # Broad match share of zero-conversion spend.
    broad_waste = sum(
        (r["_cost_z"] for r in zero_conv
         if r["_match_type"] == "broad"), Decimal(0))
    if (zero_conv_cost > 0 and broad_waste >= min_waste
            and broad_waste * 2 >= zero_conv_cost):
        share = broad_waste * 100 / zero_conv_cost
        add("warning", "broad_match_waste", 0, "(account)",
            "Broad match accounts for %s of the %s spent "
            "with zero conversions (%s percent)"
            % (fmt_money(broad_waste),
               fmt_money(zero_conv_cost), fmt_num(share)),
            "Harvest the converting search terms into exact "
            "match, add the rest as negatives, and consider "
            "phrase or exact for the worst ad groups.")

    # Device and location segments with spend, no conversions.
    for field in ("device", "location"):
        if not opts["has_" + field + "_column"]:
            continue
        segments = defaultdict(list)
        for r in rows:
            value = (r.get(field) or "").strip()
            if value:
                segments[value].append(r)
        for value in sorted(segments):
            members = segments[value]
            seg_cost = sum((m["_cost_z"] for m in members),
                           Decimal(0))
            seg_conv = sum(
                (m["_conversions_z"] for m in members),
                Decimal(0))
            if seg_cost >= min_waste and seg_conv == 0:
                add("warning", "segment_no_conversions", 0,
                    "%s: %s" % (field, value),
                    "%s segment %r spent %s across %d row(s) "
                    "with zero conversions"
                    % (field.capitalize(), value,
                       fmt_money(seg_cost), len(members)),
                    "Apply a negative bid adjustment or "
                    "exclude the segment, after checking the "
                    "landing page works there.")

    return findings


def summarize(rows, findings, opts=None):
    opts = dict(opts or {})
    opts.setdefault("min_waste", Decimal("50"))
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    denom = max(len(rows), 1)
    health = max(0, 100 - (100 * len(errors)
                           + 20 * len(warnings)) // denom)
    total_cost = sum((r["_cost_z"] for r in rows), Decimal(0))
    total_clicks = sum((r["_clicks_z"] for r in rows),
                       Decimal(0))
    total_impr = sum((r["_impressions_z"] for r in rows),
                     Decimal(0))
    total_conv = sum((r["_conversions_z"] for r in rows),
                     Decimal(0))
    total_value = sum((r["_conversion_value_z"] for r in rows),
                      Decimal(0))
    zero_conv = sorted(
        [r for r in rows if r["_conversions_z"] == 0
         and r["_cost_z"] > 0],
        key=lambda r: (-r["_cost_z"], row_label(r).lower()))
    wasted = sum((r["_cost_z"] for r in zero_conv), Decimal(0))
    broad_waste = sum(
        (r["_cost_z"] for r in zero_conv
         if r["_match_type"] == "broad"), Decimal(0))
    cpas = [r["_cost_z"] / r["_conversions_z"] for r in rows
            if r["_conversions_z"] > 0 and r["_cost_z"] > 0]
    median_cpa = median(cpas)

    wasted_rows = []
    running = Decimal(0)
    for r in zero_conv[:10]:
        running += r["_cost_z"]
        wasted_rows.append({
            "label": row_label(r),
            "campaign": (r.get("campaign") or "").strip(),
            "ad_group": (r.get("ad_group") or "").strip(),
            "match_type": r["_match_type"] or "",
            "cost": fmt_money(r["_cost_z"]),
            "clicks": fmt_count(r["_clicks_z"]),
            "running_total": fmt_money(running),
            "share_of_spend_percent": fmt_num(
                r["_cost_z"] * 100 / total_cost)
            if total_cost > 0 else "0.00",
            "running_share_percent": fmt_num(
                running * 100 / total_cost)
            if total_cost > 0 else "0.00",
        })

    negatives = negative_candidates(rows, opts["min_waste"])
    negative_list = [{
        "term": e["term"],
        "cost": fmt_money(e["cost"]),
        "clicks": fmt_count(e["clicks"]),
        "impressions": fmt_count(e["impressions"]),
        "campaigns": sorted(e["campaigns"]),
        "ad_groups": sorted(e["ad_groups"]),
    } for e in negatives]

    per_campaign = []
    if opts.get("has_campaign_column", True):
        by_campaign = defaultdict(list)
        for r in rows:
            name = (r.get("campaign") or "").strip()
            if name:
                by_campaign[name].append(r)
        for name in sorted(by_campaign):
            members = by_campaign[name]
            c_cost = sum((m["_cost_z"] for m in members),
                         Decimal(0))
            c_waste = sum(
                (m["_cost_z"] for m in members
                 if m["_conversions_z"] == 0
                 and m["_cost_z"] > 0), Decimal(0))
            c_conv = sum((m["_conversions_z"] for m in members),
                         Decimal(0))
            per_campaign.append({
                "campaign": name, "rows": len(members),
                "cost": fmt_money(c_cost),
                "conversions": fmt_count(c_conv),
                "zero_conversion_cost": fmt_money(c_waste),
                "waste_share_percent": fmt_num(
                    c_waste * 100 / c_cost) if c_cost > 0
                else "0.00",
            })

    segments = {}
    for field in ("device", "location"):
        if not opts.get("has_" + field + "_column", False):
            continue
        by_value = defaultdict(list)
        for r in rows:
            value = (r.get(field) or "").strip()
            if value:
                by_value[value].append(r)
        if not by_value:
            continue
        segments[field] = []
        for value in sorted(by_value):
            members = by_value[value]
            s_cost = sum((m["_cost_z"] for m in members),
                         Decimal(0))
            s_conv = sum(
                (m["_conversions_z"] for m in members),
                Decimal(0))
            segments[field].append({
                "value": value, "rows": len(members),
                "cost": fmt_money(s_cost),
                "conversions": fmt_count(s_conv),
            })

    by_code = Counter(f.code for f in findings)
    return {
        "rows": len(rows),
        "errors": len(errors), "warnings": len(warnings),
        "health_score": health,
        "preamble_rows_skipped": opts.get("preamble_rows", 0),
        "total_rows_skipped": opts.get("total_rows", 0),
        "total_cost": fmt_money(total_cost),
        "impressions": fmt_count(total_impr),
        "clicks": fmt_count(total_clicks),
        "conversions": fmt_count(total_conv),
        "conversion_value": fmt_money(total_value),
        "ctr_percent": fmt_num(total_clicks * 100 / total_impr)
        if total_impr > 0 else None,
        "avg_cpc": fmt_money(total_cost / total_clicks)
        if total_clicks > 0 else None,
        "cost_per_conversion": fmt_money(
            total_cost / total_conv) if total_conv > 0 else None,
        "median_row_cpa": fmt_money(median_cpa)
        if median_cpa is not None else None,
        "roas": fmt_num(total_value / total_cost)
        if total_cost > 0 else None,
        "zero_conversion_rows": len(zero_conv),
        "zero_conversion_cost": fmt_money(wasted),
        "waste_share_percent": fmt_num(
            wasted * 100 / total_cost) if total_cost > 0
        else "0.00",
        "broad_zero_conversion_cost": fmt_money(broad_waste),
        "broad_waste_share_percent": fmt_num(
            broad_waste * 100 / wasted) if wasted > 0
        else "0.00",
        "top_wasted_rows": wasted_rows,
        "negative_candidates": negative_list,
        "per_campaign": per_campaign,
        "segments": segments,
        "findings_by_code": dict(by_code.most_common()),
    }


def render_text(summary, findings, opts):
    lines = []
    lines.append("google-ads-spend-doctor %s" % VERSION)
    lines.append("Rows: %d" % summary["rows"])
    lines.append("Health score: %d/100" % summary["health_score"])
    lines.append("Errors: %d  Warnings: %d"
                 % (summary["errors"], summary["warnings"]))
    if summary["preamble_rows_skipped"] or \
            summary["total_rows_skipped"]:
        lines.append("Skipped: %d preamble row(s) above the "
                     "header, %d total row(s)"
                     % (summary["preamble_rows_skipped"],
                        summary["total_rows_skipped"]))
    lines.append("")
    lines.append("Cost: %s  Impressions: %s  Clicks: %s  "
                 "Conversions: %s  Conversion value: %s"
                 % (summary["total_cost"],
                    summary["impressions"], summary["clicks"],
                    summary["conversions"],
                    summary["conversion_value"]))
    rates = []
    if summary["ctr_percent"] is not None:
        rates.append("CTR %s percent" % summary["ctr_percent"])
    if summary["avg_cpc"] is not None:
        rates.append("Avg. CPC %s" % summary["avg_cpc"])
    if summary["cost_per_conversion"] is not None:
        rates.append("Cost per conversion %s"
                     % summary["cost_per_conversion"])
    if summary["median_row_cpa"] is not None:
        rates.append("Median row CPA %s"
                     % summary["median_row_cpa"])
    if summary["roas"] is not None:
        rates.append("ROAS %s" % summary["roas"])
    if rates:
        lines.append("  ".join(rates))
    lines.append("Zero-conversion spend: %s across %d row(s), "
                 "%s percent of cost. Broad match share of "
                 "that waste: %s percent"
                 % (summary["zero_conversion_cost"],
                    summary["zero_conversion_rows"],
                    summary["waste_share_percent"],
                    summary["broad_waste_share_percent"]))
    if summary["top_wasted_rows"]:
        lines.append("")
        lines.append("Top zero-conversion rows by wasted cost:")
        for w in summary["top_wasted_rows"]:
            lines.append(
                "  %s cost %s clicks %s running %s "
                "(%s percent of spend)"
                % (w["label"], w["cost"], w["clicks"],
                   w["running_total"],
                   w["running_share_percent"]))
    if summary["negative_candidates"]:
        lines.append("")
        lines.append("Suggested negative keywords "
                     "(zero conversions, cost at or above %s):"
                     % fmt_money(opts["min_waste"]))
        for n in summary["negative_candidates"]:
            lines.append("  %s cost %s clicks %s"
                         % (n["term"], n["cost"], n["clicks"]))
    if summary["per_campaign"]:
        lines.append("")
        lines.append("Per campaign:")
        for c in summary["per_campaign"]:
            lines.append(
                "  %s rows %d cost %s conversions %s "
                "zero-conversion %s (%s percent)"
                % (c["campaign"], c["rows"], c["cost"],
                   c["conversions"],
                   c["zero_conversion_cost"],
                   c["waste_share_percent"]))
    for field, entries in summary["segments"].items():
        lines.append("")
        lines.append("Per %s:" % field)
        for s in entries:
            lines.append("  %s rows %d cost %s conversions %s"
                         % (s["value"], s["rows"], s["cost"],
                            s["conversions"]))
    if findings:
        lines.append("")
        lines.append("Top fixes:")
        for code, count in list(
                summary["findings_by_code"].items())[:5]:
            lines.append("  %s x%d" % (code, count))
        lines.append("")
        lines.append("Findings:")
        grouped = defaultdict(list)
        for f in findings:
            grouped[(f.severity, f.code)].append(f)
        for (sev, code), group in sorted(
                grouped.items(),
                key=lambda kv: (0 if kv[0][0] == "error" else 1,
                                -len(kv[1]), kv[0][1])):
            lines.append("[%s] %s x%d" % (sev.upper(), code,
                                           len(group)))
            shown = group if opts["verbose"] \
                else group[:opts["max_examples"]]
            for f in shown:
                where = "row %d" % f.row if f.row else "file"
                lines.append("  %s %s: %s"
                             % (where, f.label, f.message))
                lines.append("    fix: %s" % f.fix)
            if len(group) > len(shown):
                lines.append("  ... and %d more (use --verbose)"
                             % (len(group) - len(shown)))
    else:
        lines.append("")
        lines.append("No findings. This export is spending "
                     "clean.")
    return "\n".join(lines) + "\n"


def render_csv(findings):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["severity", "code", "row", "label",
                     "message", "fix"])
    for f in findings:
        writer.writerow([f.severity, f.code, f.row, f.label,
                         f.message, f.fix])
    return buf.getvalue()


def render_negatives_csv(candidates):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["negative_keyword", "suggested_match_type",
                     "campaign", "ad_group", "cost", "clicks",
                     "impressions"])
    for e in candidates:
        writer.writerow([
            e["term"], "exact",
            "; ".join(sorted(e["campaigns"])),
            "; ".join(sorted(e["ad_groups"])),
            fmt_money(e["cost"]), fmt_count(e["clicks"]),
            fmt_count(e["impressions"])])
    return buf.getvalue()


def load_rows(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            raw_text = fh.read()
    except OSError as exc:
        raise UsageError("cannot read %s: %s"
                         % (path, exc.strerror or exc))
    all_rows = list(csv.reader(io.StringIO(raw_text)))
    if not any(any(c.strip() for c in cells)
               for cells in all_rows):
        raise UsageError("file is empty")

    # Find the real header: Google Ads UI exports put a title
    # row and a date range row above it. The header is the
    # first row that carries the required metric columns.
    header_idx = None
    col_for = {}
    for idx, cells in enumerate(all_rows[:25]):
        lower = [normalize_header(c) for c in cells]
        candidate = {}
        has_keyword = any(h in lower for h in FIELD_HEADERS["keyword"])
        for field, spellings in FIELD_HEADERS.items():
            for spelling in spellings:
                # Generic Editor headers like Type have other meanings
                # on campaign and location reports.
                if not has_keyword and spelling in ("criterion type", "type"):
                    continue
                if spelling in lower:
                    candidate[field] = lower.index(spelling)
                    break
        if all(f in candidate for f in REQUIRED_FIELDS):
            header_idx = idx
            col_for = candidate
            break
    if header_idx is None:
        raise UsageError(
            "missing required column(s): %s. This does not "
            "look like a Google Ads search terms, keyword or "
            "campaign export." % ", ".join(REQUIRED_FIELDS))
    header = [c.strip() for c in all_rows[header_idx]]
    preamble = sum(1 for cells in all_rows[:header_idx]
                   if any(c.strip() for c in cells))

    rows = []
    total_rows = 0
    for idx, cells in enumerate(
            all_rows[header_idx + 1:], start=header_idx + 2):
        if not any(c.strip() for c in cells):
            continue
        record = {"_row": idx,
                  "_extra_cells": max(0, len(cells) - len(header))}
        for field, col in col_for.items():
            record[field] = cells[col] if col < len(cells) else ""
        label_values = [record.get(f, "") for f in
                        ("campaign", "ad_group", "keyword",
                         "search_term")]
        if any(TOTAL_RE.match((v or "").strip())
               for v in label_values):
            total_rows += 1
            continue
        if "keyword" in record and "match_type" not in record:
            record["keyword"], record["match_type"] = editor_keyword(
                record["keyword"])
        rows.append(record)
    meta = {"preamble_rows": preamble, "total_rows": total_rows}
    return rows, header, col_for, meta


def build_parser():
    p = argparse.ArgumentParser(
        prog="google-ads-spend-doctor",
        description="Audit a Google Ads search terms, keyword "
                    "or campaign CSV export offline: "
                    "zero-conversion spend ranked by waste, "
                    "high cost per conversion, duplicate "
                    "keywords, broad match waste, low quality "
                    "scores, paused rows still spending, "
                    "segment waste and tracking errors, plus "
                    "a suggested negative keyword list.")
    p.add_argument("csv_file",
                   help="Google Ads CSV export path")
    p.add_argument("--format", choices=["text", "json", "csv"],
                   default="text")
    p.add_argument("--json", action="store_true",
                   help="shortcut for --format json")
    p.add_argument("--check", action="store_true",
                   help="CI gate: exit 1 when any error is found")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 on warnings as well as errors")
    p.add_argument("--fail-on", choices=["error", "warning",
                                         "never"],
                   default="error")
    p.add_argument("--min-waste", type=Decimal,
                   default=Decimal("50"), metavar="COST",
                   help="cost threshold for zero-conversion "
                        "and segment findings and the negative "
                        "keyword list (default 50)")
    p.add_argument("--min-clicks", type=int, default=10,
                   metavar="CLICKS",
                   help="minimum clicks before a zero-conversion "
                        "row is flagged as an error, so small "
                        "samples are not judged (default 10)")
    p.add_argument("--target-cpa", type=Decimal, default=None,
                   metavar="COST",
                   help="flag rows whose cost per conversion "
                        "is above this. Default: twice the "
                        "account median row CPA")
    p.add_argument("--negatives-out", metavar="FILE",
                   help="write the suggested negative keyword "
                        "list to this CSV file")
    p.add_argument("--verbose", action="store_true",
                   help="show every finding, not just examples")
    p.add_argument("--max-examples", type=int, default=3)
    p.add_argument("--out", help="write the report to this file")
    p.add_argument("--version", action="version",
                   version="google-ads-spend-doctor " + VERSION)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt = "json" if args.json else args.format
    try:
        rows, header, col_for, meta = load_rows(args.csv_file)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    opts = {
        "verbose": args.verbose,
        "max_examples": max(args.max_examples, 0),
        "min_waste": args.min_waste,
        "min_clicks": args.min_clicks,
        "target_cpa": args.target_cpa,
        "preamble_rows": meta["preamble_rows"],
        "total_rows": meta["total_rows"],
    }
    for field in FIELD_HEADERS:
        opts["has_" + field + "_column"] = field in col_for
    findings = audit(rows, opts)
    summary = summarize(rows, findings, opts)
    if args.negatives_out:
        candidates = negative_candidates(rows, args.min_waste)
        try:
            with open(args.negatives_out, "w", newline="",
                      encoding="utf-8") as fh:
                fh.write(render_negatives_csv(candidates))
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.negatives_out, exc.strerror or exc),
                  file=sys.stderr)
            return 2
    if fmt == "json":
        report = json.dumps(
            {"tool": "google-ads-spend-doctor",
             "version": VERSION, "summary": summary,
             "findings": [f.as_dict() for f in findings]},
            indent=2) + "\n"
    elif fmt == "csv":
        report = render_csv(findings)
    else:
        report = render_text(summary, findings, opts)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(report)
        except OSError as exc:
            print("error: cannot write %s: %s"
                  % (args.out, exc.strerror or exc),
                  file=sys.stderr)
            return 2
    else:
        sys.stdout.write(report)
    fail_on = args.fail_on
    if args.strict:
        fail_on = "warning"
    elif args.check:
        fail_on = "error"
    if fail_on == "never":
        return 0
    if summary["errors"]:
        return 1
    if fail_on == "warning" and summary["warnings"]:
        return 1
    return 0


def main_entry():
    sys.exit(main())


if __name__ == "__main__":
    main_entry()
