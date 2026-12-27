#!/usr/bin/env python3
"""doctor-mcp: an MCP server that exposes the doctor audit CLIs as tools.

Zero dependencies, Python 3.10+ standard library only. Speaks the Model
Context Protocol over stdio using newline-delimited JSON-RPC 2.0. Each
tool wraps one vendored doctor CLI from the tools/ directory: the CSV
text supplied by the caller is written to a temporary file, the CLI is
run on it with --json, and its JSON report is returned.

Only protocol messages are written to stdout. Diagnostics go to stderr.
"""

import json
import os
import subprocess
import sys
import tempfile

SERVER_NAME = "doctor-mcp"
SERVER_VERSION = "1.9.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools")

# ---------------------------------------------------------------------------
# Tool definitions.
#
# Each entry maps a tool name to its vendored module and its options. An
# option entry is (property name, CLI flag, kind, schema fragment), where
# kind is "value" (pass flag plus value), "flag" (pass the flag only when
# the boolean value is true), "no_flag" (the boolean defaults to true in
# the CLI, so pass the --no-... flag only when the value is false), or
# "users_file" / "file" (the value is file text written to a second
# temporary file whose path is passed), or "positional_file" (the value
# is file text written to a temporary file passed as an extra positional
# argument, for CLIs that take two input files). A tool may also carry
# "fixed_args": arguments always passed and never exposed, used to turn
# off exit-code behavior that is on by default in the CLI.
# ---------------------------------------------------------------------------

_CSV_PROP = {
    "type": "string",
    "description": "The CSV export contents to audit",
}

_AS_OF_PROP = {
    "type": "string",
    "description": "Date to compare timestamps against, for example "
                   "2026-12-05. A date-only value is interpreted the same "
                   "way the CLI interprets it. Default: now.",
}


def _int_prop(description, default):
    return {"type": "integer", "description": description, "default": default}


def _num_prop(description, default):
    return {"type": "number", "description": description, "default": default}


def _str_prop(description):
    return {"type": "string", "description": description}


TOOLS = [
    {
        "name": "audit_carrier_safety",
        "module": "carrier_safety_doctor.py",
        "description": (
            "Audit a motor carrier safety snapshot CSV against FMCSA "
            "intervention thresholds and broker vetting rules. Flags CSA "
            "BASIC percentiles at or above the intervention threshold, "
            "Conditional or Unsatisfactory safety ratings, out-of-service "
            "rates above the configured limit, carriers with too few "
            "inspections to score, stale snapshots, and malformed rows. "
            "Pass the CSV export contents as csv; tune the out-of-service "
            "limit, minimum inspections, and stale window with the "
            "optional properties. Returns the full audit report as JSON."
        ),
        "options": [
            ("oos_limit", "--oos-limit", "value",
             _num_prop("An out-of-service rate above this percent is "
                       "flagged.", 20)),
            ("min_inspections", "--min-inspections", "value",
             _int_prop("A carrier with fewer inspections than this is "
                       "flagged as too thin to score.", 5)),
            ("crashes_limit", "--crashes-limit", "value",
             {"type": "integer",
              "description": "Flag more than this many reportable "
                             "crashes in 24 months. Disabled when "
                             "not set."}),
            ("stale_days", "--stale-days", "value",
             _int_prop("A snapshot older than this many days is flagged "
                       "as stale.", 90)),
            ("as_of", "--as-of", "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": "audit_support_queue",
        "module": "support_queue_doctor.py",
        "description": (
            "Audit an open support queue snapshot CSV for queue health "
            "problems: tickets older than the old-ticket threshold, "
            "unassigned old tickets, tickets stuck in pending or on-hold, "
            "first-response breaches, agents carrying more open tickets "
            "than the overload limit, and stale tickets with no recent "
            "activity. Pass the CSV export contents as csv; tune the "
            "thresholds with the optional properties. Returns the full "
            "audit report as JSON."
        ),
        "options": [
            ("old_hours", "--old-hours", "value",
             _int_prop("An open, pending, or on-hold ticket older than "
                       "this many hours is flagged as old.", 72)),
            ("stale_hours", "--stale-hours", "value",
             _int_prop("A ticket with no activity for more than this "
                       "many hours is stale.", 48)),
            ("max_open", "--max-open", "value",
             _int_prop("Most open tickets allowed per agent before "
                       "overload is flagged.", 20)),
            ("as_of", "--as-of", "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": "audit_zendesk_sla",
        "module": "zendesk_sla_doctor.py",
        "description": (
            "Audit a Zendesk SLA export CSV (one row per ticket per SLA "
            "metric) for breaches, near misses, and tickets with no SLA "
            "coverage. Reports breached rows and minutes, per-policy, "
            "per-priority, per-metric, and per-group breach rates, "
            "unsolved tickets within the risk percent of their target, "
            "and unsolved tickets older than the stale window. Pass the "
            "CSV export contents as csv; use group to audit one Zendesk "
            "group only. Returns the full audit report as JSON."
        ),
        "options": [
            ("as_of", "--as-of", "value", dict(_AS_OF_PROP)),
            ("group", "--group", "value",
             _str_prop("Audit only rows for this Zendesk group.")),
            ("risk_pct", "--risk-pct", "value",
             _num_prop("An unsolved ticket within this percent of its "
                       "target is at risk.", 25)),
            ("stale_days", "--stale-days", "value",
             _num_prop("An unsolved ticket older than this many days "
                       "is stale.", 7)),
        ],
    },
    {
        "name": "audit_zendesk_organizations",
        "module": "zendesk_organization_doctor.py",
        "description": (
            "Audit a Zendesk organizations CSV export for the sprawl that "
            "pollutes ticket pickers, routing conditions, and reports: "
            "organizations with zero users, organizations with no ticket "
            "activity inside the idle window, organizations not updated "
            "inside the stale window, duplicate names, domains, or "
            "external ids, organizations with no domain, and user email "
            "domains that match no organization. Pass the CSV export "
            "contents as csv, and optionally a users CSV export as "
            "users_csv to enable the domain checks. Returns the full "
            "audit report as JSON."
        ),
        "options": [
            ("idle_days", "--idle-days", "value",
             _int_prop("An organization with users and no ticket for "
                       "more than this many days is idle.", 180)),
            ("stale_days", "--stale-days", "value",
             _int_prop("An organization not updated for more than this "
                       "many days is stale.", 365)),
            ("users_csv", "--users-file", "users_file",
             _str_prop("Contents of a users CSV export (user id, email, "
                       "org id) used to check user email domains "
                       "against organization domains.")),
            ("as_of", "--as-of", "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": "audit_truck_hos",
        "module": "truck_hos_doctor.py",
        "description": (
            "Audit an ELD duty-status CSV export against the FMCSA hours "
            "of service rules in 49 CFR Part 395. Checks the 11-hour "
            "driving limit, the 14-hour on-duty window, the 30-minute "
            "break after 8 cumulative driving hours, and the 60/70-hour "
            "cycle limit, and reports every violation per driver and "
            "day with the rule it breaks. Pass the CSV export contents "
            "as csv; set cycle to the fallback cycle limit and "
            "break_minutes to the required break length, and use "
            "drivers to limit the audit to named driver ids. Returns "
            "the full audit report as JSON."
        ),
        "options": [
            ("as_of", "--as-of", "value", dict(_AS_OF_PROP)),
            ("drivers", "--drivers", "value",
             _str_prop("Comma-separated driver ids to audit, for "
                       "example \"D-101,D-102\". Rows for other "
                       "drivers are ignored.")),
            ("cycle", "--cycle", "value",
             {"type": "integer", "enum": [60, 70],
              "description": "Cycle limit in hours when a row has no "
                             "cycle_limit, 60 or 70.",
              "default": 70}),
            ("break_minutes", "--break-minutes", "value",
             _num_prop("Break length in minutes required after 8 "
                       "cumulative driving hours.", 30)),
        ],
    },
    {
        "name": "audit_woo_attributes",
        "module": "woo_attribute_doctor.py",
        "description": (
            "Audit a WooCommerce product attributes CSV export for "
            "catalog mess: duplicate terms (the same name ignoring case, "
            "separators, and plurals), terms with inconsistent slugs for "
            "the same name, empty terms with no products, attributes "
            "with no terms, and terms used on exactly one product. Pass "
            "the CSV export contents as csv; set min_products to also "
            "flag terms used on more than one but fewer than that many "
            "products. Returns the full audit report as JSON."
        ),
        "options": [
            ("min_products", "--min-products", "value",
             _int_prop("Minimum products a term should be used on; "
                       "terms used on more than one but fewer than this "
                       "many products are flagged. 0 turns the check "
                       "off.", 0)),
            ("as_of", "--as-of", "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": "audit_woo_reviews",
        "module": "woo_review_doctor.py",
        "description": (
            "Audit a WooCommerce product reviews CSV export for the "
            "problems that quietly cost a store sales: negative reviews "
            "with no owner reply, negative reviews left unanswered past "
            "the reply window, pending reviews overdue for moderation, "
            "fake-review patterns such as one author leaving many "
            "reviews, and products whose average rating is dragged down "
            "or built on too few reviews. Pass the CSV export contents "
            "as csv; tune the reply window and minimum review count "
            "with the optional properties. Returns the full audit "
            "report as JSON."
        ),
        "options": [
            ("reply_days", "--reply-days", "value",
             _int_prop("A negative review unanswered more than this "
                       "many days is overdue, and a pending review "
                       "older than this is overdue for moderation.", 7)),
            ("min_reviews", "--min-reviews", "value",
             _int_prop("A product with fewer reviews than this has too "
                       "few reviews.", 5)),
            ("as_of", "--as-of", "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": "audit_wp_roles",
        "module": "wp_role_doctor.py",
        "description": (
            "Audit a WordPress roles CSV export for role problems: "
            "custom roles holding a dangerous capability, built-in "
            "roles drifted from the WordPress core defaults, custom "
            "roles holding near-admin capability counts, legacy level "
            "capabilities, stale custom roles with zero users, and an "
            "administrator role with too many users. Pass the CSV "
            "export contents as csv; tune the stale window, the "
            "near-admin capability count, and the administrator user "
            "limit with the optional properties. Returns the full "
            "audit report as JSON."
        ),
        "options": [
            ("stale_days", "--stale-days", "value",
             _int_prop("Days since the last modification after which a "
                       "custom role with zero users counts as stale.",
                       365)),
            ("near_admin_caps", "--near-admin-caps", "value",
             _int_prop("Capabilities held by a custom role that count "
                       "as near-admin.", 40)),
            ("max_admins", "--max-admins", "value",
             _int_prop("Users on the administrator role above which it "
                       "counts as too many.", 5)),
            ("as_of", "--as-of", "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_amazon_settlement',
        "module": 'amazon_settlement_doctor.py',
        "description": (
            'Audit an Amazon Seller Central settlement report (flat file '
            'V2, TSV or CSV) offline for totals that do not add up, '
            'duplicate lines, over refunds, fee rate outliers, reserve '
            'holds, and repeated small adjustment leaks. Pass the '
            'settlement report contents as csv. Returns the full audit '
            'report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('tolerance', '--tolerance', "value",
             _num_prop('Money difference allowed before a total or refund mismatch is flagged.', 0.01)),
            ('max_fee_rate', '--max-fee-rate', "value",
             _num_prop('Fees as a share of item price above which a SKU is flagged, as a fraction.', 0.5)),
            ('leak_count', '--leak-count', "value",
             _int_prop('Repeated small adjustment lines of one description before a leak is flagged; 0 switches the check off.', 3)),
            ('leak_max_amount', '--leak-max-amount', "value",
             _num_prop('Largest absolute amount that still counts as a small adjustment line.', 5.0)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_asana_task',
        "module": 'asana_task_doctor.py',
        "description": (
            'Audit an Asana project CSV export offline for overdue, '
            'unassigned, stale and very old open tasks, duplicate task '
            'ids and names, orphaned subtasks, blocked-by errors, and '
            'date and section contradictions. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('An open task not modified for at least this many days is stale.', 30)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_broker_credit',
        "module": 'broker_credit_doctor.py',
        "description": (
            'Audit a broker payment history CSV export for slow pay, overdue '
            'invoices, and concentration risk. Pass the CSV export contents as '
            'csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('slow_days', '--slow-days', "value",
             _int_prop('A broker averaging more than this many days to pay is a slow payer.', 45)),
            ('max_share', '--max-share', "value",
             _int_prop('One broker carrying more than this percent of invoiced revenue is a concentration risk.', 25)),
            ('writeoff_days', '--writeoff-days', "value",
             _int_prop('An unpaid invoice more than this many days past due is bond claim territory.', 90)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_broker_quickpay',
        "module": 'broker_quickpay_doctor.py',
        "description": (
            'Audit a broker payment and quick-pay CSV export for quick-pay '
            'fees above a cap, loads where quick pay cost more than '
            'factoring, invoices paid after standard terms with no quick '
            'pay, duplicate payments, quick-pay fees on factored invoices, '
            'and bad data. Pass the CSV export contents as csv. Returns the '
            'full audit report as JSON.'
        ),
        "options": [
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('fee_cap', '--fee-cap', "value",
             _num_prop('Quick-pay fee percent above which a load is flagged.', 3)),
            ('factor_rate', '--factor-rate', "value",
             _num_prop('Factoring rate percent used for the quick-pay versus factoring comparison.', 3)),
        ],
    },
    {
        "name": 'audit_calendly_booking',
        "module": 'calendly_booking_doctor.py',
        "description": (
            'Audit a Calendly invitee CSV export offline for double '
            'bookings, missing buffers, cancellations that never '
            'rebooked, reschedule loops, invitee timezone no-show '
            'risk, blank intake answers, and bookings outside working '
            'hours. Pass the CSV export contents as csv. Returns the '
            'full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('buffer_minutes', '--buffer-minutes', "value",
             _int_prop('Minimum gap between meetings on one host calendar; 0 switches the check off.', 10)),
            ('work_start', '--work-start', "value",
             {"type": "string", "description": 'Working day start HH:MM.', "default": '09:00'}),
            ('work_end', '--work-end', "value",
             {"type": "string", "description": 'Working day end HH:MM.', "default": '17:00'}),
            ('host_utc_offset', '--host-utc-offset', "value",
             _num_prop('Host clock UTC offset in hours, for invitee local time; 0 reads start times as UTC.', 0)),
            ('min_lead_hours', '--min-lead-hours', "value",
             _num_prop('Bookings made closer than this many hours to the start are flagged.', 1)),
            ('max_lead_days', '--max-lead-days', "value",
             _int_prop('Bookings made further out than this many days are flagged.', 90)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_carrier_insurance',
        "module": 'carrier_insurance_doctor.py',
        "description": (
            'Audit a carrier insurance certificates CSV export against the FMCSA '
            'minimums and broker vetting standards: liability below the floor for '
            'the operation type, cargo below the broker standard, expired and '
            'soon-expiring policies, missing cargo cover, duplicate certificates, '
            'and bad data. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "options": [
            ('expiry_days', '--expiry-days', "value",
             _int_prop('How far ahead a policy may expire before it counts as expiring soon.', 30)),
            ('min_liability', '--min-liability', "value",
             _num_prop('Liability floor the user requires, in dollars.', 750000.0)),
            ('min_cargo', '--min-cargo', "value",
             _num_prop('Cargo floor the user requires, in dollars.', 100000.0)),
            ('hazmat', '--hazmat', "flag",
             {"type": "boolean", "description": 'Apply the hazmat liability floor of 1000000 to every certificate (the hazmat-high tier of 5000000 still applies where the row says so).', "default": False}),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('carrier', '--carrier', 'value',
             _str_prop('Audit only certificates matching this carrier name (case-insensitive).')),
        ],
    },
    {
        "name": 'audit_carrier_onboarding',
        "module": 'carrier_onboarding_doctor.py',
        "description": (
            'Audit a carrier onboarding packet CSV export for missing documents, '
            'expired or low-limit insurance, inactive FMCSA authority, and '
            'duplicate MC numbers. Pass the CSV export contents as csv. Returns '
            'the full audit report as JSON.'
        ),
        "options": [
            ('min_liability', '--min-liability', "value",
             _int_prop('A liability limit below this amount in dollars is too low.', 750000)),
            ('min_cargo', '--min-cargo', "value",
             _int_prop('A cargo limit below this amount in dollars is too low.', 100000)),
            ('expiry_days', '--expiry-days', "value",
             _int_prop('Insurance expiring within this many days counts as expiring soon.', 30)),
            ('new_entrant_days', '--new-entrant-days', "value",
             _int_prop('Authority granted within this many days counts as a new entrant.', 548)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_clickup_task',
        "module": 'clickup_task_doctor.py',
        "description": (
            'Audit a ClickUp task CSV export offline for overdue, unassigned, stale and very old open tasks, duplicate task ids and names, missing priorities, time spent versus estimate overruns, orphaned subtasks, and tag case variants. Pass the CSV export contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', 'value',
             _int_prop('An open task not updated for at least this many days is stale.', 30)),
            ('as_of', '--as-of', 'value',
             dict(_AS_OF_PROP)),
            ('verbose', '--verbose', 'flag',
             {'type': 'boolean', 'description': 'Show every finding, not just examples.', 'default': False}),
            ('max_examples', '--max-examples', 'value',
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_chat_transcript',
        "module": 'chat_transcript_doctor.py',
        "description": (
            'Audit a LiveChat or support chat transcript CSV export. Pass the CSV '
            'export contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('max_first_response', '--max-first-response', "value",
             _int_prop('Flag first responses slower than this many seconds.', 120)),
            ('min_duration', '--min-duration', "value",
             _int_prop('Flag unresolved chats lasting at least this many seconds.', 900)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_csv_data',
        "module": 'csv_data_doctor.py',
        "description": (
            'Profile a CSV file: missing values, types, numeric stats, '
            'duplicates, and shape problems. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "options": [
            ('delimiter', '--delimiter', "value",
             {"type": "string", "description": 'Field delimiter.', "default": ','}),
        ],
    },
    {
        "name": 'audit_dispatch_schedule',
        "module": 'dispatch_schedule_doctor.py',
        "description": (
            'Audit a dispatch schedule CSV export for double-booked drivers and '
            'trucks, missed pickup windows, and missing travel gaps. Pass the CSV '
            'export contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('min_gap_hours', '--min-gap-hours', "value",
             _num_prop('A travel gap below this many hours between delivery and the next pickup is flagged.', 2.0)),
            ('past_grace_hours', '--past-grace-hours', "value",
             _num_prop('Pickups up to this many hours past the as-of date are tolerated, for a truck already rolling.', 0.0)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_driver_qualification',
        "module": 'driver_qualification_doctor.py',
        "description": (
            'Audit a driver qualification file CSV export for missing DQ file '
            'items, expired CDL or medical certificates, a stale MVR, an overdue '
            'annual review, a missing road test, and a late previous-employer '
            'inquiry. Pass the CSV export contents as csv. Returns the full audit '
            'report as JSON.'
        ),
        "options": [
            ('expiry_days', '--expiry-days', "value",
             _int_prop('A CDL or medical certificate expiring within this many days counts as expiring soon.', 30)),
            ('mvr_days', '--mvr-days', "value",
             _int_prop('An MVR older than this many days counts as stale.', 365)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_etsy_listing',
        "module": 'etsy_listing_doctor.py',
        "description": (
            'Audit an Etsy listings CSV download offline for unused tag '
            'slots, tags over 20 characters, duplicate tags, titles and '
            'SKUs, thin titles and descriptions, missing photos, '
            'materials and SKUs, copy-pasted tag sets, and sold-out '
            'active listings. Pass the CSV download contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('min_tags', '--min-tags', "value",
             _int_prop('Warn below this many tags.', 13)),
            ('min_images', '--min-images', "value",
             _int_prop('Warn below this many images.', 3)),
            ('min_title', '--min-title', "value",
             _int_prop('Warn on titles shorter than this many characters.', 40)),
            ('min_description', '--min-description', "value",
             _int_prop('Warn on descriptions shorter than this many characters.', 200)),
            ('low_stock', '--low-stock', "value",
             _int_prop('Warn at or below this quantity.', 1)),
            ('copy_tag_min', '--copy-tag-min', "value",
             _int_prop('Identical tag sets on this many listings warn.', 3)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_eventbrite_attendee',
        "module": 'eventbrite_attendee_doctor.py',
        "description": (
            'Audit an Eventbrite attendee CSV export offline for '
            'duplicate attendees, refunded or canceled tickets still '
            'on the door list, checked-in dead tickets, quantity and '
            'price mismatches, typo and disposable emails, capacity '
            'overruns, and no-show rate by ticket type. Pass the CSV '
            'export contents as csv. Returns the full audit report '
            'as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('capacity', '--capacity', "value",
             {"type": "integer", "description": 'Venue capacity; live registrations above it are an error.'}),
            ('ticket_prices', '--ticket-price', "repeat_value",
             {"type": "array", "items": {"type": "string"},
              "description": 'Expected price per ticket type as NAME=PRICE entries, for example ["General Admission=25"].'}),
            ('max_tickets_per_email', '--max-tickets-per-email', "value",
             _int_prop('Warn when one email holds more live tickets than this; 0 switches it off.', 4)),
            ('no_show_threshold', '--no-show-threshold', "value",
             _num_prop('No-show rate at or above which a ticket type is flagged after the event, as a fraction.', 0.5)),
            ('min_group', '--min-group', "value",
             _int_prop('Smallest ticket-type group the rate checks judge.', 5)),
            ('late_registration_hours', '--late-registration-hours', "value",
             _num_prop('Grace hours after event start before a registration counts as late.', 0)),
            ('price_tolerance', '--price-tolerance', "value",
             _num_prop('Money difference ignored by the price checks.', 0.01)),
            ('question_columns', '--question-columns', "value",
             _str_prop('Comma-separated header names to treat as custom question answers even without a question mark.')),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_freshdesk_ticket',
        "module": 'freshdesk_ticket_doctor.py',
        "description": (
            'Audit a Freshdesk tickets CSV export for unassigned, '
            'unreplied, overdue, reopened, and stuck tickets. Pass the '
            'CSV export contents as csv. Returns the full audit report '
            'as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('first_response_hours', '--first-response-hours', "value",
             _num_prop('An open ticket with no first response more than this many hours after creation is late.', 4)),
            ('stale_days', '--stale-days', "value",
             _int_prop('An open or pending ticket older than this many days is stale, and a resolved ticket not closed after this many days is stale.', 14)),
            ('dup_days', '--dup-days', "value",
             _int_prop('Two tickets from the same requester with the same subject within this many days are duplicates.', 7)),
            ('urgent_days', '--urgent-days', "value",
             _int_prop('An urgent ticket open more than this many days is an error.', 1)),
            ('high_days', '--high-days', "value",
             _int_prop('A high priority ticket open more than this many days is a warning.', 3)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Findings shown per code in the text report.', 5)),
        ],
    },
    {
        "name": 'audit_gorgias_ticket',
        "module": 'gorgias_ticket_doctor.py',
        "description": (
            'Audit a Gorgias tickets CSV export for unassigned, unreplied, '
            'stale, snoozed-forever, duplicated, and unhappy-but-closed '
            'tickets. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('first_response_hours', '--first-response-hours', "value",
             _num_prop('An open ticket with no first response more than this many hours after creation is late.', 4)),
            ('stale_days', '--stale-days', "value",
             _int_prop('An open or snoozed ticket with no activity for more than this many days is stale.', 14)),
            ('dup_days', '--dup-days', "value",
             _int_prop('Two not-closed tickets from the same customer with the same or near-same subject within this many days are duplicates.', 7)),
            ('urgent_days', '--urgent-days', "value",
             _int_prop('An urgent ticket open more than this many days is an error.', 1)),
            ('high_days', '--high-days', "value",
             _int_prop('A high priority ticket open more than this many days is a warning.', 3)),
            ('many_messages', '--many-messages', "value",
             _int_prop('An open ticket with at least this many messages is flagged; 0 switches the check off.', 20)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_google_ads_spend',
        "module": 'google_ads_spend_doctor.py',
        "description": (
            'Audit a Google Ads search terms, keyword or campaign CSV '
            'export offline: zero-conversion spend ranked by waste, '
            'high cost per conversion, duplicate keywords, broad match '
            'waste, low quality scores, paused rows still spending, '
            'segment waste, tracking errors, and a suggested negative '
            'keyword list in the report. Pass the CSV export contents '
            'as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('min_waste', '--min-waste', "value",
             _num_prop('Cost threshold for zero-conversion and segment findings and the negative keyword list.', 50)),
            ('min_clicks', '--min-clicks', "value",
             _int_prop('Minimum clicks before a zero-conversion row is flagged as an error, so small samples are not judged.', 10)),
            ('target_cpa', '--target-cpa', "value",
             {"type": "number", "description": 'Flag rows whose cost per conversion is above this. Default: twice the account median row CPA.'}),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_hubspot_contact',
        "module": 'hubspot_contact_doctor.py',
        "description": (
            'Audit a HubSpot contacts CSV export offline: invalid and '
            'mistyped addresses, duplicates by email and phone, missing '
            'name, company, owner and phone, lifecycle and lead status '
            'contradictions, opted-out contacts in a mailable export, '
            'never-engaged and stale contacts, and role, disposable and '
            'free-mail addresses. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('Days with no activity before a contact counts as stale; exactly this many counts.', 180)),
            ('never_engaged_days', '--never-engaged-days', "value",
             _int_prop('Minimum contact age before no activity ever counts as never engaged.', 30)),
            ('bulk_threshold', '--bulk-threshold', "value",
             _int_prop('Same-day same-source contacts needed to flag a bulk import smell, when they are also at least 20 percent of the export.', 10)),
            ('as_of', '--as-of', "value",
             _str_prop('Judge staleness as of this date, as YYYY-MM-DD. Default: newest date in the file.')),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_ifta_fuel',
        "module": 'ifta_fuel_doctor.py',
        "description": (
            'Audit IFTA mileage and fuel CSV exports before the quarterly '
            'return: MPG band and outliers, odometer gaps, missing receipt '
            'fields, duplicates, reefer fuel, and a per-jurisdiction '
            'summary. Pass the mileage CSV contents as csv and the fuel '
            'purchase CSV contents as fuel_csv. Returns the full audit '
            'report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "required_extra": ["fuel_csv"],
        "options": [
            ('fuel_csv', '', "positional_file",
             _str_prop('Contents of the fuel purchase CSV export, audited alongside the mileage CSV passed as csv.')),
            ('quarter', '--quarter', "value",
             _str_prop('Quarter to audit, for example 2026Q4; rows outside it are errors and are excluded from totals.')),
            ('min_mpg', '--min-mpg', "value",
             _num_prop('Flag fleet MPG under this.', 4.0)),
            ('max_mpg', '--max-mpg', "value",
             _num_prop('Flag fleet MPG over this.', 12.0)),
            ('gap_miles', '--gap-miles', "value",
             _num_prop('Flag an odometer gap over this many miles.', 10)),
            ('mpg_outlier_pct', '--mpg-outlier-pct', "value",
             _num_prop('Flag a unit whose MPG is more than this percent from the fleet median.', 25)),
            ('max_fill_gallons', '--max-fill-gallons', "value",
             _num_prop('Flag a single fill over this many gallons.', 300)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Findings shown per code in the text report.', 5)),
        ],
    },
    {
        "name": 'audit_intercom_fin',
        "module": 'intercom_fin_doctor.py',
        "description": (
            'Audit an Intercom conversations CSV export offline, with a '
            'focus on Fin: resolutions the customer rated badly, reopened '
            'or marked not helpful, dropped escalations, resolutions with '
            'no source, stale and unassigned open work, CSAT '
            'contradictions, duplicates and bad dates. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('Days with no update before an open conversation counts as stale; exactly this many counts.', 7)),
            ('escalation_days', '--escalation-days', "value",
             _int_prop('Days open before a Fin-routed or priority conversation counts as aging; exactly this many counts.', 3)),
            ('first_response_sla_minutes', '--first-response-sla-minutes', "value",
             _int_prop('First response target in minutes.', 240)),
            ('low_csat_threshold', '--low-csat-threshold', "value",
             _int_prop('Ratings at or below this count as low CSAT.', 2)),
            ('as_of', '--as-of', "value",
             _str_prop('Judge aging as of this date, as YYYY-MM-DD. Default: newest date in the file.')),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_fuel_card',
        "module": 'fuel_card_doctor.py',
        "description": (
            'Audit a fuel card transactions CSV export for fraud and billing '
            'patterns: over-tank fills, duplicate fills, odometer regression, '
            'implausible MPG, off-hours fills, non-fuel purchases, price '
            'mismatches, and shared cards. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "options": [
            ('tank_capacity', '--tank-capacity', "value",
             _num_prop('Tank capacity in gallons; a fill above it is flagged.', 150.0)),
            ('min_gap', '--min-gap', "value",
             _int_prop('Minimum minutes between fills on one unit before the later fill counts as a duplicate.', 30)),
            ('min_mpg', '--min-mpg', "value",
             _num_prop('Lowest plausible MPG between fills.', 4.0)),
            ('max_mpg', '--max-mpg', "value",
             _num_prop('Highest plausible MPG between fills.', 12.0)),
            ('hours_start', '--hours-start', "value",
             {"type": "string", "description": 'Operating hours start as HH:MM.', "default": '05:00'}),
            ('hours_end', '--hours-end', "value",
             {"type": "string", "description": 'Operating hours end as HH:MM.', "default": '23:00'}),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_fuel_tax',
        "module": 'fuel_tax_doctor.py',
        "description": (
            'Audit a quarterly IFTA fuel tax records CSV export for audit '
            'triggers before the return goes in. Pass the CSV export contents as '
            'csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('rates_file', '--rates-file', 'file',
             _str_prop('CSV of jurisdiction tax rates (jurisdiction,rate) used to compute net tax per jurisdiction.')),
            ('total_miles', '--total-miles', "value",
             {"type": "number", "description": 'Declared quarterly total miles, checked against the sum of jurisdiction miles (a TOTAL row in the CSV does the same thing).'}),
            ('min_mpg', '--min-mpg', "value",
             _num_prop('A fleet MPG below this is flagged as implausible.', 4.0)),
            ('max_mpg', '--max-mpg', "value",
             _num_prop('A fleet MPG above this is flagged as implausible.', 8.0)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_jira_issue',
        "module": 'jira_issue_doctor.py',
        "description": (
            'Audit a Jira issues CSV export for done issues with no '
            'resolution, overdue and stale open issues, unassigned high '
            'priority work, missing story points, and backlog '
            'contradictions. Pass the CSV export contents as csv. Returns '
            'the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('An open issue not updated for at least this many days is stale.', 30)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_klaviyo_list',
        "module": 'klaviyo_list_doctor.py',
        "description": (
            'Audit a Klaviyo list, segment or profile CSV export '
            'offline: invalid and mistyped addresses, duplicates, '
            'suppression leakage, missing consent, never-engaged and '
            'unengaged profiles, role and disposable addresses, '
            'repeated bounces, and the active profile bill. Pass the '
            'CSV export contents as csv. Returns the full audit '
            'report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('unengaged_days', '--unengaged-days', "value",
             _int_prop('Days with no engagement before a profile counts as unengaged; exactly this many counts.', 90)),
            ('min_received', '--min-received', "value",
             _int_prop('Emails received with no engagement before a profile counts as never engaged.', 5)),
            ('bulk_threshold', '--bulk-threshold', "value",
             _int_prop('Same-day same-source profiles needed to flag a bulk import smell, when they are also at least 20 percent of the export.', 10)),
            ('as_of', '--as-of', "value",
             _str_prop('Judge engagement as of this date, as YYYY-MM-DD. Default: newest date in the file.')),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_linear_issue',
        "module": 'linear_issue_doctor.py',
        "description": (
            'Audit a Linear issue CSV export offline for stale, unassigned, unestimated, and overdue open issues, duplicate issue ids and titles, missing priorities, and status, cycle, and date contradictions. Pass the CSV export contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', 'value',
             _int_prop('An open issue not updated for at least this many days is stale.', 30)),
            ('as_of', '--as-of', 'value',
             dict(_AS_OF_PROP)),
            ('verbose', '--verbose', 'flag',
             {'type': 'boolean', 'description': 'Show every finding, not just examples.', 'default': False}),
            ('max_examples', '--max-examples', 'value',
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_livechat_rating',
        "module": 'livechat_rating_doctor.py',
        "description": (
            'Audit a LiveChat chat ratings CSV export for overdue '
            'bad-rating follow-ups, bad rating clusters, slow first '
            'responses with bad ratings, long unrated chats, and good '
            'ratings with complaint comments. Pass the CSV export contents '
            'as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('followup_days', '--followup-days', "value",
             _int_prop('A bad rating older than this many days with no follow-up note is overdue.', 1)),
            ('min_duration', '--min-duration', "value",
             _int_prop('An unrated chat longer than this many seconds is flagged.', 600)),
            ('slow_response', '--slow-response', "value",
             _int_prop('A first response slower than this many seconds counts as slow.', 300)),
            ('cluster_min', '--cluster-min', "value",
             _int_prop('An agent or group with at least this many bad ratings counts as a cluster.', 3)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_load_board',
        "module": 'load_board_doctor.py',
        "description": (
            'Audit a load board CSV export for loads priced below cost per mile, '
            'deadhead that pushes the all-in rate below cost, duplicate postings, '
            'and stale pickups. Pass the CSV export contents as csv. Returns the '
            'full audit report as JSON.'
        ),
        "options": [
            ('cost_per_mile', '--cost-per-mile', "value",
             _num_prop("The carrier's cost per mile, in dollars, used to price every load.", 2.34)),
            ('min_margin', '--min-margin', "value",
             _num_prop('Minimum profit per mile above cost required on the all-in rate; loads that clear cost but not cost plus this margin are flagged.', 0.0)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_mailchimp_audience',
        "module": 'mailchimp_audience_doctor.py',
        "description": (
            'Audit a Mailchimp audience CSV export offline for status '
            'contradictions, consent proof, engagement rot, tag hygiene, '
            'duplicates, and cleanup candidates. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('Days with no update, open or click before a subscriber is stale.', 180)),
            ('bulk_threshold', '--bulk-threshold', "value",
             _int_prop('Same-day same-source contacts needed to flag a bulk import smell.', 10)),
            ('as_of', '--as-of', "value",
             _str_prop('Judge staleness as of this date, as YYYY-MM-DD. Default: newest date in the file.')),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_merchant_feed',
        "module": 'merchant_feed_doctor.py',
        "description": (
            'Audit a Google Merchant Center product feed file (TSV or CSV) '
            'for the problems that cause disapprovals or limited '
            'eligibility: missing required attributes, duplicate ids, bad '
            'GTINs, malformed prices, missing brand or identifiers, '
            'invalid availability and condition values, broken links, '
            'orphan variant groups, expired offers and sale windows, and '
            'apparel rows missing gender, age group, color, or size. Pass '
            'the feed file contents as csv. Returns the full audit report '
            'as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('delimiter', '--delimiter', "value",
             {"type": "string", "enum": ["auto", "tab", "comma", "semicolon"],
              "description": 'Feed delimiter. Auto means tab wins if the header line contains a tab, else comma.',
              "default": 'auto'}),
            ('today', '--today', "value",
             _str_prop('Date for expiry and sale window checks, as YYYY-MM-DD. Default: system date.')),
            ('apparel_check', '--no-apparel-check', "no_flag",
             {"type": "boolean", "description": 'Check apparel attributes. Set false to skip the apparel attribute check.', "default": True}),
            ('shipping_check', '--no-shipping-check', "no_flag",
             {"type": "boolean", "description": 'Check shipping presence. Set false to skip the shipping check, for merchants who set shipping in account settings.', "default": True}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Expand summarized warnings (no additional images, missing shipping) into per-row findings.', "default": False}),
        ],
    },
    {
        "name": 'audit_paypal_transaction',
        "module": 'paypal_transaction_doctor.py',
        "description": (
            'Audit a PayPal activity download CSV offline for gross '
            'and fee not adding up to net, duplicate transaction ids, '
            'refunds over or matching no original, fee rate outliers, '
            'unresolved holds, conversion rate jumps, and repeat '
            'chargebacks. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('tolerance', '--tolerance', "value",
             _num_prop('Money difference allowed before a net or refund mismatch is flagged.', 0.01)),
            ('fee_rate', '--fee-rate', "value",
             _num_prop('Expected fee percentage as a fraction, for the fee outlier check.', 0.0349)),
            ('fee_fixed', '--fee-fixed', "value",
             _num_prop('Expected fixed fee per sale, for the fee outlier check.', 0.49)),
            ('fx_tolerance', '--fx-tolerance', "value",
             _num_prop('Relative deviation from the day median conversion rate before a conversion is flagged, as a fraction.', 0.05)),
            ('large_transfer', '--large-transfer', "value",
             _num_prop('Withdrawal size at or above which an exactly round amount is flagged as an owner draw smell.', 1000)),
            ('stale_days', '--stale-days', "value",
             _int_prop('Age in days after which a pending or held row is called stale in its finding.', 21)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_pipedrive_deal',
        "module": 'pipedrive_deal_doctor.py',
        "description": (
            'Audit a Pipedrive deals CSV export offline: rotting deals, '
            'missing close dates, probability and stage contradictions, '
            'duplicate deals, mixed currencies, and forecast hygiene. Pass '
            'the CSV export contents as csv. Returns the full audit report '
            'as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('Days with no activity before an open deal with no next activity is rotting; 0 switches rotting off.', 14)),
            ('overdue_days', '--overdue-days', "value",
             _int_prop('Days past the expected close date before it is an error instead of a warning.', 30)),
            ('high_value', '--high-value', "value",
             _num_prop('Value at or above which a deal won the day it was created is flagged.', 10000)),
            ('dup_days', '--dup-days', "value",
             _int_prop('Window for duplicate open deals; 0 means no window.', 90)),
            ('as_of', '--as-of', "value",
             _str_prop('Judge staleness, rotting, and future dates as of this date, as YYYY-MM-DD.')),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_quickbooks_invoice',
        "module": 'quickbooks_invoice_doctor.py',
        "description": (
            'Audit a QuickBooks Online invoices CSV export offline: '
            'duplicate numbers, line items that do not sum to the total, '
            'paid invoices with an open balance, overdue aging, missing '
            'customers, due dates and terms, voided balances and currency '
            'mixing. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('as_of', '--as-of', "value",
             _str_prop('Date overdue, stale and future checks are measured against, as YYYY-MM-DD. Default: today.')),
            ('tolerance', '--tolerance', "value",
             _num_prop('Allowed rounding gap for money checks.', 0.01)),
            ('stale_days', '--stale-days', "value",
             _int_prop('Flag unpaid invoices older than this many days.', 90)),
            ('concentration_threshold', '--concentration-threshold', "value",
             _num_prop('Flag one customer owing more than this percent of the open balance.', 50)),
            ('currency', '--currency', "value",
             _str_prop('Expected currency, for example USD; invoices in another currency are errors.')),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_salesforce_lead',
        "module": 'salesforce_lead_doctor.py',
        "description": (
            'Audit a Salesforce Leads CSV export offline: invalid and '
            'mistyped addresses, duplicates by email and phone, missing '
            'last name, company, owner, email and phone, converted leads in '
            'open statuses, opted-out and do-not-call leads in a working '
            'export, never-contacted New leads, stale open leads, and role, '
            'disposable and free-mail addresses. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('Days with no activity before an open lead counts as stale; exactly this many counts.', 90)),
            ('new_lead_days', '--new-lead-days', "value",
             _int_prop('Days a New lead can sit with no activity before it counts as never contacted; exactly this many counts.', 7)),
            ('bulk_threshold', '--bulk-threshold', "value",
             _int_prop('Leads created in the same minute needed to flag a bulk import smell, when they are also at least 20 percent of the export.', 10)),
            ('as_of', '--as-of', "value",
             _str_prop('Judge staleness as of this date, as YYYY-MM-DD. Default: newest date in the file.')),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_shopify_customer',
        "module": 'shopify_customer_doctor.py',
        "description": (
            'Audit a Shopify customers CSV export offline for duplicate '
            'emails, marketing consent contradictions, incomplete '
            'default addresses, spend and order count contradictions, '
            'and bad data. Pass the CSV export contents as csv. Returns '
            'the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_shopify_order',
        "module": 'shopify_order_doctor.py',
        "description": (
            'Audit a Shopify orders CSV export offline for total and '
            'line-sum mismatches, refunds over total, paid orders stuck '
            'unfulfilled, status and date contradictions, incomplete '
            'shipping addresses, suspect duplicate orders, and bad '
            'data. Pass the CSV export contents as csv. Returns the '
            'full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('as_of', '--as-of', "value",
             _str_prop('Audit date for age checks, as YYYY-MM-DD. Default: today.')),
            ('stale_days', '--stale-days', "value",
             _int_prop('Paid unfulfilled age limit in days.', 3)),
            ('pending_days', '--pending-days', "value",
             _int_prop('Pending or authorized age limit in days.', 7)),
            ('tolerance', '--tolerance', "value",
             _num_prop('Money comparison tolerance.', 0.02)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_shopify_product',
        "module": 'shopify_product_doctor.py',
        "description": (
            'Audit a Shopify product CSV export (current or legacy '
            'headers) offline, before import, for rows Shopify would skip '
            'or reject and silent corruptions it accepts without a word, '
            'such as duplicate SKUs and compare-at prices below the '
            'price. Pass the CSV export contents as csv. Returns the '
            'full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('active_only', '--active-only', "flag",
             {"type": "boolean", "description": 'Narrow missing barcode, zero price, no image and Google category warnings to active published products.', "default": False}),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Expand summarized warnings into per-row findings.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example handles per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_square_payment',
        "module": 'square_payment_doctor.py',
        "description": (
            'Audit a Square transactions CSV offline for net sales, '
            'total collected and net total that do not follow from '
            'gross, discounts, tax, tip and fees, duplicate payment '
            'ids, refunds matching no sale, fee rate outliers, cash '
            'rows carrying fees, and deposit batches that will not '
            'match the bank line. Pass the CSV export contents as '
            'csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('tolerance', '--tolerance', "value",
             _num_prop('Money difference allowed before a money equation mismatch is flagged.', 0.01)),
            ('fee_rate_tolerance', '--fee-rate-tolerance', "value",
             _num_prop('Effective fee rate distance from the file median, as a fraction, before a card sale is flagged.', 0.02)),
            ('tip_rate_max', '--tip-rate-max', "value",
             _num_prop('Tip as a share of net sales, as a fraction, above which a sale is flagged.', 0.5)),
            ('outlier_days', '--outlier-days', "value",
             _int_prop('Days from the file median date after which a row date is flagged as outside the export range.', 92)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_stripe_payout',
        "module": 'stripe_payout_doctor.py',
        "description": (
            'Audit a Stripe payout reconciliation or balance transaction '
            'CSV export offline: net mismatches, payout totals, duplicate '
            'ids, oversized refunds, unmatched disputes, fee rate '
            'outliers, and rows stuck in the balance. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('max_fee_rate', '--max-fee-rate', "value",
             _num_prop('Flag charges whose fee rate is above this percent.', 5)),
            ('tolerance_cents', '--tolerance-cents', "value",
             _num_prop('Allowed rounding gap in cents for net and payout checks.', 1)),
            ('currency', '--currency', "value",
             _str_prop('Expected payout currency, for example usd; rows in another currency are errors.')),
            ('amount_unit', '--amount-unit', "value",
             {"type": "string", "enum": ["auto", "cents", "dollars"],
              "description": 'Unit of amount, fee and net. Auto: decimal points mean dollars, whole numbers mean cents.',
              "default": 'auto'}),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_support_agent',
        "module": 'support_agent_doctor.py',
        "description": (
            'Audit a support ticket CSV export for agent performance: slow first '
            'replies, slow resolutions, reopens, escalations, and CSAT. Pass the '
            'CSV export contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('max_first_reply_hours', '--max-first-reply-hours', "value",
             _num_prop('A first reply slower than this many hours is a breach.', 4)),
            ('max_resolution_hours', '--max-resolution-hours', "value",
             _num_prop('A resolution slower than this many hours is a breach.', 48)),
            ('max_replies', '--max-replies', "value",
             _int_prop('A ticket with more replies than this took too many replies.', 10)),
            ('max_open', '--max-open', "value",
             _int_prop('An agent with more open tickets than this is overloaded.', 15)),
            ('max_reopen_rate', '--max-reopen-rate', "value",
             _int_prop('An agent reopening more than this percentage of tickets needs coaching.', 20)),
            ('min_csat', '--min-csat', "value",
             _int_prop('An agent below this CSAT good rate needs coaching.', 80)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_support_csat',
        "module": 'support_csat_doctor.py',
        "description": (
            'Analyze a CSAT survey CSV export: averages, per-agent scores, and '
            'follow-up flags. Pass the CSV export contents as csv. Returns the '
            'full audit report as JSON.'
        ),
        "options": [
            ('scale', '--scale', "value",
             {"type": "integer", "enum": [5, 10],
              "description": 'Survey scale, 5 or 10.',
              "default": 5}),
            ('min_average', '--min-average', "value",
             {"type": "number", "description": 'Per-agent minimum average (default: 3.5 on a 5 scale, 7.0 on a 10 scale).'}),
            ('min_responses', '--min-responses', "value",
             _int_prop('Scored responses before an agent is judged.', 3)),
            ('low_threshold', '--low-threshold', "value",
             {"type": "integer", "description": 'Score at or below which a response is low (default: 2 on a 5 scale, 4 on a 10 scale).'}),
            ('sent', '--sent', "value",
             {"type": "integer", "description": 'Surveys sent, to report the response rate.'}),
            ('min_response_rate', '--min-response-rate', "value",
             _num_prop('Minimum response rate as a fraction.', 0.1)),
        ],
    },
    {
        "name": 'audit_support_escalation',
        "module": 'support_escalation_doctor.py',
        "description": (
            'Audit a support ticket CSV export for escalation and reopen '
            'problems. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "options": [
            ('reopen_days', '--reopen-days', "value",
             _int_prop('A reopen within this many days of resolution is a quick reopen.', 7)),
            ('max_escalations', '--max-escalations', "value",
             _int_prop('Most escalations allowed per ticket.', 2)),
            ('escalation_hours', '--escalation-hours', "value",
             _int_prop('A first escalation later than this many hours after opening is slow.', 24)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_support_handoff',
        "module": 'support_handoff_doctor.py',
        "description": (
            'Audit a support ticket transfer log CSV for excessive '
            'transfers, group bounces, reopens after handoff, transfers '
            'before a first reply, and missing handoff notes. Pass the CSV '
            'export contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('max_transfers', '--max-transfers', "value",
             _int_prop('Most transfers allowed before a ticket is flagged as excessive.', 2)),
            ('reopen_days', '--reopen-days', "value",
             _int_prop('A reopen within this many days of resolution counts as a reopen after handoff.', 7)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_support_knowledge',
        "module": 'support_knowledge_doctor.py',
        "description": (
            'Audit a help center article CSV export for stale articles, zero-view '
            'articles, articles with no votes, and articles never updated. Pass '
            'the CSV export contents as csv. Returns the full audit report as '
            'JSON.'
        ),
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('An article not updated within this many days counts as stale.', 365)),
            ('min_views', '--min-views', "value",
             _int_prop('A published article with fewer views than this counts as zero-view.', 1)),
            ('new_days', '--new-days', "value",
             _int_prop('An article created within this many days is too new to count as zero-view, no-votes, or never-updated.', 30)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_ticket_tag',
        "module": 'ticket_tag_doctor.py',
        "description": (
            'Audit a support ticket CSV export for tag hygiene. Pass the CSV '
            'export contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('tags_column', '--tags-column', "value",
             {"type": "string", "description": 'Name of the tags column.', "default": 'tags'}),
            ('id_column', '--id-column', 'value',
             _str_prop('Name of the ticket id column (default: id, else ticket_id, else row number).')),
            ('dictionary', '--dictionary', 'file',
             _str_prop('File of approved tags, one per line.')),
            ('max_tags', '--max-tags', "value",
             _int_prop('Most tags allowed per ticket.', 10)),
            ('min_uses', '--min-uses', "value",
             _int_prop('A tag used fewer times than this is flagged single-use.', 2)),
        ],
    },
    {
        "name": 'audit_toggl_timesheet',
        "module": 'toggl_timesheet_doctor.py',
        "description": (
            'Audit a Toggl Track detailed report CSV offline for '
            'overlapping and duplicate entries, forgotten timers, '
            'missing project, client, description and tags, weekend '
            'and outside-hours work, billable entries with no rate or '
            'a wrong amount, and weekly totals over capacity. Pass '
            'the CSV export contents as csv. Returns the full audit '
            'report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('max_entry_hours', '--max-entry-hours', "value",
             _num_prop('Single entry length in hours over which a long-entry warning fires.', 12)),
            ('forgotten_hours', '--forgotten-hours', "value",
             _num_prop('Single entry length in hours over which a forgotten-timer error fires.', 24)),
            ('min_entry_minutes', '--min-entry-minutes', "value",
             _num_prop('Entry length in minutes under which a short-entry warning fires.', 2)),
            ('work_start', '--work-start', "value",
             _int_prop('Work day start hour, 0 to 23.', 7)),
            ('work_end', '--work-end', "value",
             _int_prop('Work day end hour, 1 to 24.', 20)),
            ('allow_weekends', '--allow-weekends', "flag",
             {"type": "boolean", "description": 'Do not warn about Saturday and Sunday work.', "default": False}),
            ('daily_capacity', '--daily-capacity', "value",
             _num_prop('Hours per user per day over which a warning fires.', 12)),
            ('weekly_capacity', '--weekly-capacity', "value",
             _num_prop('Hours per user per ISO week over which a warning fires.', 45)),
            ('min_billable_share', '--min-billable-share', "value",
             _num_prop('Billable share floor as a fraction, judged once a user passes 20 hours.', 0.5)),
            ('amount_tolerance', '--amount-tolerance', "value",
             _num_prop('Money difference allowed before an amount that does not follow from rate and duration is flagged.', 0.05)),
            ('duration_tolerance_minutes', '--duration-tolerance-minutes', "value",
             _num_prop('Minutes of drift allowed between the stated duration and start to end.', 2)),
            ('break_minutes', '--break-minutes', "value",
             _num_prop('Gap in minutes that counts as a break on a day of 6 hours or more.', 30)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_trello_board',
        "module": 'trello_board_doctor.py',
        "description": (
            'Audit a Trello board CSV export offline for overdue, stale, unowned, and unlabeled open cards, duplicate card ids and titles, Done-list cards with incomplete checklists, label case variants, archived cards, and WIP-heavy lists. Pass the CSV export contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('stale_days', '--stale-days', 'value',
             _int_prop('An open card not updated for at least this many days is stale.', 30)),
            ('as_of', '--as-of', 'value',
             dict(_AS_OF_PROP)),
            ('verbose', '--verbose', 'flag',
             {'type': 'boolean', 'description': 'Show every finding, not just examples.', 'default': False}),
            ('max_examples', '--max-examples', 'value',
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_truck_detention',
        "module": 'truck_detention_doctor.py',
        "description": (
            'Audit a detention billing CSV export for unbilled, underbilled, and '
            'underpaid detention. Pass the CSV export contents as csv. Returns '
            'the full audit report as JSON.'
        ),
        "options": [
            ('free_hours', '--free-hours', "value",
             _num_prop('Free hours before detention starts when a row leaves free_hours blank.', 2.0)),
            ('min_rate', '--min-rate', "value",
             _num_prop('A detention rate below this many dollars per hour is flagged as low.', 50.0)),
            ('claim_days', '--claim-days', "value",
             _int_prop('A claim filed more than this many days after check-out is late.', 7)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_truck_inspection',
        "module": 'truck_inspection_doctor.py',
        "description": (
            'Audit a fleet DVIR and pre-trip inspection CSV export for missed '
            'inspections, uncertified defects, and inspection problems. Pass the '
            'CSV export contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_truck_maintenance',
        "module": 'truck_maintenance_doctor.py',
        "description": (
            'Audit a fleet maintenance schedule CSV for overdue and missing '
            'services. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "options": [
            ('due_days', '--due-days', "value",
             _int_prop('Flag services due within this many days.', 14)),
            ('due_miles', '--due-miles', "value",
             _int_prop('Flag services due within this many miles.', 500)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_truck_toll',
        "module": 'truck_toll_doctor.py',
        "description": (
            'Audit a toll transactions CSV export for duplicate charges, tolls '
            'with no load, tolls above a per-state cap, tolls with no receipt, '
            'tolls on out-of-service days, and tolls in states the fleet never '
            'operated in. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "options": [
            ('cap_file', '--cap-file', 'file',
             _str_prop('CSV with state,cap columns that overrides the built-in per-state caps.')),
            ('loads_file', '--loads-file', 'file',
             _str_prop('CSV with load_id,truck,date columns used to check tolls against assigned loads.')),
            ('out_of_service_file', '--out-of-service-file', 'file',
             _str_prop('CSV with truck,date columns listing days each truck was out of service.')),
            ('states_file', '--states-file', 'file',
             _str_prop('CSV with a state column listing the states the fleet operates in.')),
            ('dup_minutes', '--dup-minutes', "value",
             _int_prop('Time window in minutes inside which the same tag at the same facility counts as a duplicate charge.', 30)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_typeform_response',
        "module": 'typeform_response_doctor.py',
        "description": (
            'Audit a Typeform responses CSV export offline for duplicate, speeder, partial, and fake responses, invalid, typo, disposable, and role emails, hidden field gaps, and score contradictions. Pass the CSV export contents as csv. Returns the full audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('min_seconds', '--min-seconds', 'value',
             _int_prop('A response submitted in under this many seconds is a speeder.', 10)),
            ('as_of', '--as-of', 'value',
             dict(_AS_OF_PROP)),
            ('verbose', '--verbose', 'flag',
             {'type': 'boolean', 'description': 'Show every finding, not just examples.', 'default': False}),
            ('max_examples', '--max-examples', 'value',
             _int_prop('Example findings per check code in text mode.', 5)),
        ],
    },
    {
        "name": 'audit_woo_abandoned_cart',
        "module": 'woo_abandoned_cart_doctor.py',
        "description": (
            'Audit a WooCommerce abandoned carts CSV export for recoverable value '
            'and cart problems. Pass the CSV export contents as csv. Returns the '
            'full audit report as JSON.'
        ),
        "options": [
            ('min_value', '--min-value', "value",
             _num_prop('A cart worth at least this much with a reachable email is high value.', 100.0)),
            ('stale_days', '--stale-days', "value",
             _int_prop('A cart abandoned more than this many days ago is stale.', 30)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_woo_coupon',
        "module": 'woo_coupon_doctor.py',
        "description": (
            'Audit a WooCommerce coupons CSV export. Pass the CSV export contents '
            'as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('status', '--status', 'value',
             _str_prop('Only audit coupons with this status, for example publish.')),
        ],
    },
    {
        "name": 'audit_woo_customer',
        "module": 'woo_customer_doctor.py',
        "description": (
            'Audit a WooCommerce customers CSV export for duplicate accounts, '
            'zero-order accounts, spam signups, missing billing details, and '
            'failed only order histories. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "options": [
        ],
    },
    {
        "name": 'audit_woo_inventory',
        "module": 'woo_inventory_doctor.py',
        "description": (
            'Audit a WooCommerce inventory CSV export for stock problems. Pass '
            'the CSV export contents as csv. Returns the full audit report as '
            'JSON.'
        ),
        "options": [
            ('reorder_point', '--reorder-point', "value",
             _int_prop('Reorder point used when a row has none of its own.', 0)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_woo_order',
        "module": 'woo_order_doctor.py',
        "description": (
            'Audit a WooCommerce orders CSV export for common data problems. Pass '
            'the CSV export contents as csv. Returns the full audit report as '
            'JSON.'
        ),
        "options": [
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('pending_days', '--pending-days', "value",
             _int_prop('Days before a pending or on-hold order counts as stuck.', 7)),
            ('tolerance', '--tolerance', "value",
             {"type": "number", "description": 'Allowed difference between line-item sum and order total, for example 0.05 (default: 0.01).'}),
            ('status', '--status', 'value',
             _str_prop('Only audit orders with this status, for example completed.')),
        ],
    },
    {
        "name": 'audit_woo_payment',
        "module": 'woo_payment_doctor.py',
        "description": (
            'Audit a WooCommerce payment attempts CSV export for lost revenue, '
            'card-testing bursts, and failing gateways. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('A pending payment older than this many days is stale.', 7)),
            ('max_failure_rate', '--max-failure-rate', "value",
             _int_prop('A gateway failing more than this percentage of decided payments is flagged.', 20)),
            ('burst_count', '--burst-count', "value",
             _int_prop('Failed payments from one email within the burst window that count as card testing.', 3)),
            ('burst_hours', '--burst-hours', "value",
             _int_prop('Hours in the card-testing burst window.', 24)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_woo_product',
        "module": 'woo_product_doctor.py',
        "description": (
            'Audit a WooCommerce products CSV export for common catalog problems. '
            'Pass the CSV export contents as csv. Returns the full audit report '
            'as JSON.'
        ),
        "options": [
            ('min_words', '--min-words', "value",
             _int_prop('Minimum description words before a description counts as thin.', 20)),
            ('status', '--status', 'value',
             _str_prop('Only audit products with this status, for example published or draft.')),
        ],
    },
    {
        "name": 'audit_woo_refund',
        "module": 'woo_refund_doctor.py',
        "description": (
            'Audit a WooCommerce refunds CSV export. Pass the CSV export contents '
            'as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('max_rate', '--max-rate', "value",
             _num_prop('Flag products above this share of all refunds, in percent.', 20.0)),
            ('max_days', '--max-days', "value",
             _int_prop('Flag refunds more than this many days after purchase.', 30)),
            ('high_value', '--high-value', "value",
             _num_prop('Full refunds at or above this order total are flagged.', 100.0)),
            ('status', '--status', 'value',
             _str_prop('Only audit refunds with this status, for example completed.')),
        ],
    },
    {
        "name": 'audit_woo_shipping',
        "module": 'woo_shipping_doctor.py',
        "description": (
            'Audit a WooCommerce shipping zones CSV export for configuration '
            'mistakes. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "options": [
        ],
    },
    {
        "name": 'audit_woo_subscription',
        "module": 'woo_subscription_doctor.py',
        "description": (
            'Audit a WooCommerce Subscriptions CSV export for renewal and billing '
            'problems. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "options": [
            ('grace_days', '--grace-days', "value",
             _int_prop('Days past the renewal date before it counts as overdue.', 1)),
            ('hold_days', '--hold-days', "value",
             _int_prop('Flag on-hold subscriptions held longer than this.', 14)),
            ('renewal_window', '--renewal-window', "value",
             _int_prop('Flag renewals due within this many days.', 7)),
            ('trial_window', '--trial-window', "value",
             _int_prop('Flag trials ending within this many days.', 7)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_woo_tax',
        "module": 'woo_tax_doctor.py',
        "description": (
            'Audit a WooCommerce tax rates CSV export. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('orders_file', '--orders-file', 'file',
             _str_prop('Orders CSV with a billing country column, to flag countries with orders but no rate.')),
            ('max_rate', '--max-rate', "value",
             _num_prop('Flag rates above this percent, and compound stacks above it.', 30.0)),
        ],
    },
    {
        "name": 'audit_woo_variation',
        "module": 'woo_variation_doctor.py',
        "description": (
            'Audit a WooCommerce product variations CSV export for unpriced, '
            'mispriced, and duplicated variations. Pass the CSV export contents '
            'as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('max_variations', '--max-variations', "value",
             _int_prop('A parent with more variations than this is flagged.', 50)),
            ('min_price', '--min-price', 'value',
             _str_prop('Warn for every variation whose regular price is below this floor.')),
            ('ending_days', '--ending-days', "value",
             {"type": "integer", "description": 'Warn for every enabled variation whose sale ends within N days after the as-of date.'}),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_woo_webhook',
        "module": 'woo_webhook_doctor.py',
        "description": (
            'Audit a WooCommerce webhook delivery log CSV export for '
            'failed, redirected, duplicated, and missing deliveries. Pass '
            'the CSV export contents as csv. Returns the full audit report '
            'as JSON.'
        ),
        "options": [
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('orders_file', '--orders', 'file',
             _str_prop('File of expected order ids, one per line, or a CSV with an Order ID column, used to flag missing deliveries.')),
            ('fail_streak', '--fail-streak', "value",
             _int_prop('A failure count above this is an error.', 5)),
            ('idle_days', '--idle-days', "value",
             _int_prop('Days with no delivery before a webhook counts as idle.', 30)),
        ],
    },
    {
        "name": 'audit_wp_autoload',
        "module": 'wp_autoload_doctor.py',
        "description": (
            'Audit a WordPress wp_options CSV export for autoload bloat: '
            'total size over the 800 KB Site Health threshold, single '
            'options over 150 KB, orphaned options, expired transients, '
            'stale and empty autoloaded options, and duplicate names. Pass '
            'the CSV export contents as csv. Returns the full audit report '
            'as JSON.'
        ),
        "options": [
            ('max_total_kb', '--max-total-kb', "value",
             _int_prop('Total autoloaded size over this many KB is flagged.', 800)),
            ('max_option_kb', '--max-option-kb', "value",
             _int_prop('A single autoloaded option over this many KB is flagged.', 150)),
            ('stale_days', '--stale-days', "value",
             _int_prop('An autoloaded option not updated in more than this many days is flagged as stale.', 365)),
            ('active_plugins_file', '--active-plugins', 'file',
             _str_prop('Text file with one active plugin slug per line, used for the orphaned option check.')),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_comment',
        "module": 'wp_comment_doctor.py',
        "description": (
            'Audit a WordPress comments CSV export for stale unapproved comments, '
            'spam patterns, duplicate comments, comments on old posts, authors '
            'with no approved comment, and bad data. Pass the CSV export contents '
            'as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('max_links', '--max-links', "value",
             _int_prop('Maximum links in a comment before it is flagged.', 3)),
            ('max_age_days', '--max-age-days', "value",
             _int_prop('Days a comment may stay unapproved before it counts as stale.', 30)),
            ('min_words', '--min-words', "value",
             _int_prop('Minimum words in a comment body.', 3)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_database',
        "module": 'wp_database_doctor.py',
        "description": (
            'Audit a WordPress database tables CSV export for tables over '
            'a size cap, tables with overhead above a cap, MyISAM tables, '
            'orphaned tables matching no active plugin, tables with zero '
            'rows but size above a cap, tables not optimized in a long '
            'time, missing core tables, duplicate table prefixes, and '
            'tables whose collation differs from the site default. Pass '
            'the CSV export contents as csv. Returns the full audit '
            'report as JSON.'
        ),
        "options": [
            ('max_table_mb', '--max-table-mb', "value",
             _num_prop('Total size in MB above which a table counts as oversized.', 100)),
            ('max_overhead_mb', '--max-overhead-mb', "value",
             _num_prop('Overhead in MB above which a table counts as having too much overhead.', 10)),
            ('stale_days', '--stale-days', "value",
             _int_prop('Days since the last optimization after which a table counts as stale.', 180)),
            ('active_plugins_file', '--active-plugins', 'file',
             _str_prop('File listing the active plugins, one per line, used for the orphaned tables check.')),
            ('site_collation', '--site-collation', "value",
             {"type": "string", "description": 'Site collation every table is compared against.', "default": 'utf8mb4_unicode_ci'}),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_form',
        "module": 'wp_form_doctor.py',
        "description": (
            'Audit a WordPress form submissions CSV export for spam, link drops, '
            'too-fast submissions, duplicates, and unanswered genuine leads. Pass '
            'the CSV export contents as csv. Returns the full audit report as '
            'JSON.'
        ),
        "options": [
            ('min_seconds', '--min-seconds', "value",
             _int_prop('Submissions from the same sender faster than this many seconds apart are too fast for a human.', 5)),
            ('max_links', '--max-links', "value",
             _int_prop('A message with more links than this is a link drop.', 2)),
            ('unanswered_days', '--unanswered-days', "value",
             _num_prop('A genuine lead unanswered longer than this many days is overdue.', 3)),
            ('min_words', '--min-words', "value",
             _int_prop('A message with fewer words than this is a short message.', 3)),
            ('burst_count', '--burst-count', "value",
             _int_prop('A sender with this many submissions in the burst window is bursting.', 3)),
            ('burst_hours', '--burst-hours', "value",
             _int_prop('The burst window in hours.', 24)),
            ('spam_phrases_file', '--spam-phrases-file', 'file',
             _str_prop('UTF-8 file of extra spam phrases, one per line; blanks and # comments ignored.')),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_login',
        "module": 'wp_login_doctor.py',
        "description": (
            'Audit a WordPress login activity CSV export for brute-force '
            'bursts, credential stuffing, password spraying, success '
            'after failures, failures against unknown usernames, admin '
            'logins outside business hours, logins from a new IP, and '
            'IPs that kept failing after a lockout. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('burst_count', '--burst-count', "value",
             _int_prop('Failures from one IP inside the burst window that count as a brute-force burst.', 10)),
            ('burst_minutes', '--burst-minutes', "value",
             _int_prop('Minutes in the brute-force and credential stuffing window.', 60)),
            ('stuffing_users', '--stuffing-users', "value",
             _int_prop('Distinct usernames tried by one IP inside the burst window that count as credential stuffing.', 5)),
            ('spray_ips', '--spray-ips', "value",
             _int_prop('Distinct IPs trying one username inside the spray window that count as password spraying.', 5)),
            ('spray_hours', '--spray-hours', "value",
             _int_prop('Hours in the password spraying window.', 24)),
            ('users_file', '--users-file', 'file',
             _str_prop('File of real usernames, one per line; without it only the built-in probe names are flagged as unknown usernames.')),
            ('business_hours', '--business-hours', "value",
             {"type": "string", "description": 'Business hours as HH:MM-HH:MM, for the admin login check.', "default": '08:00-18:00'}),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_media',
        "module": 'wp_media_doctor.py',
        "description": (
            'Audit a WordPress media library CSV export for missing or weak alt '
            'text, oversized originals, duplicate files, unused images, and '
            'unsupported formats. Pass the CSV export contents as csv. Returns '
            'the full audit report as JSON.'
        ),
        "options": [
            ('used_file', '--used-file', 'file',
             _str_prop('File listing image URLs or file names found in site content, one per line.')),
            ('max_size', '--max-size', "value",
             _int_prop('Maximum file size in bytes before an image counts as oversized.', 1000000)),
            ('max_width', '--max-width', "value",
             _int_prop('Maximum image width in pixels before an image counts as large.', 2560)),
            ('max_alt', '--max-alt', "value",
             _int_prop('Maximum alt text length in characters.', 125)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_multisite',
        "module": 'wp_multisite_doctor.py',
        "description": (
            'Audit a WordPress multisite users CSV export for role-less accounts, '
            'admin sprawl, and sites with no administrator. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('A last login older than this many days is flagged as stale.', 180)),
            ('max_admins', '--max-admins', "value",
             _int_prop('A site with more administrators than this is flagged.', 3)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_plugin_audit',
        "module": 'wp_plugin_audit_doctor.py',
        "description": (
            'Audit a WordPress plugin inventory CSV export for stale and '
            'abandoned plugins, inactive plugins still installed, plugins tested '
            'only up to an old WordPress version, plugins needing a newer PHP, '
            'available updates, low install counts, duplicate slugs, and bad '
            'data. Pass the CSV export contents as csv. Returns the full audit '
            'report as JSON.'
        ),
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('A plugin not updated in more than this many days is flagged as stale.', 365)),
            ('abandoned_days', '--abandoned-days', "value",
             _int_prop('A plugin not updated in more than this many days is flagged as abandoned.', 730)),
            ('min_installs', '--min-installs', "value",
             _int_prop('A plugin with fewer active installs than this is flagged as low installs.', 1000)),
            ('current_wp', '--current-wp', "value",
             {"type": "string", "description": 'Current WordPress version, for the tested-up-to lag check.', "default": '6.9'}),
            ('max_wp_lag', '--max-wp-lag', "value",
             _int_prop('A plugin tested up to more than this many minor WordPress releases behind the current version is an error instead of a warning.', 2)),
            ('current_php', '--current-php', "value",
             {"type": "string", "description": 'PHP version the site runs, for the required PHP check.', "default": '8.2'}),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_post',
        "module": 'wp_post_doctor.py',
        "description": (
            'Audit a WordPress posts CSV export for stale and thin posts, missing '
            'featured images, excerpts, and categories, duplicate titles and '
            'slugs, and stale drafts. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('A published post not updated in more than this many days is flagged as stale.', 365)),
            ('min_words', '--min-words', "value",
             _int_prop('A published post with fewer words than this is flagged as thin.', 300)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_post_schedule',
        "module": 'wp_post_schedule_doctor.py',
        "description": (
            'Audit a WordPress posts CSV export for missed schedules and '
            'scheduling problems. Pass the CSV export contents as csv. Returns '
            'the full audit report as JSON.'
        ),
        "options": [
            ('grace_minutes', '--grace-minutes', "value",
             _int_prop('A post this many minutes past its scheduled time is still just due, not missed.', 60)),
            ('soon_hours', '--soon-hours', "value",
             _int_prop('A post scheduled within this many hours is publishing soon.', 24)),
            ('stale_days', '--stale-days', "value",
             _int_prop('A draft untouched for this many days is stale.', 30)),
            ('long_missed_days', '--long-missed-days', "value",
             _int_prop('A post missed for more than this many days is long missed.', 7)),
            ('max_future_days', '--max-future-days', "value",
             _int_prop('A post scheduled more than this many days out is far future.', 90)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_redirect',
        "module": 'wp_redirect_doctor.py',
        "description": (
            'Audit a WordPress redirects CSV mapping. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('gone_file', '--gone-file', 'file',
             _str_prop('File listing deleted URLs or paths, one per line, to check targets against.')),
        ],
    },
    {
        "name": 'audit_wp_revision',
        "module": 'wp_revision_doctor.py',
        "description": (
            'Audit a WordPress post revisions CSV export for posts over a '
            'revision cap, revisions older than a retention window, high '
            'revision-to-content ratios, revisions by deleted or unknown '
            'users, autosave-only bloat on drafts, and posts with revisions '
            'but no published version. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "options": [
            ('max_revisions', '--max-revisions', "value",
             _int_prop('A post with more revisions than this is flagged as over the cap.', 10)),
            ('retention_days', '--retention-days', "value",
             _int_prop('Revisions older than this many days are flagged as stale.', 365)),
            ('ratio_limit', '--ratio-limit', "value",
             _num_prop('A published post with more revisions per 100 words than this is flagged.', 3)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_seo',
        "module": 'wp_seo_doctor.py',
        "description": (
            'Audit a WordPress pages CSV export for on-page SEO problems. Pass '
            'the CSV export contents as csv. Returns the full audit report as '
            'JSON.'
        ),
        "options": [
            ('max_title', '--max-title', "value",
             _int_prop('Flag titles above this length.', 60)),
            ('min_title', '--min-title', "value",
             _int_prop('Flag titles below this length.', 30)),
            ('max_description', '--max-description', "value",
             _int_prop('Flag meta descriptions above this length.', 160)),
            ('min_description', '--min-description', "value",
             _int_prop('Flag meta descriptions below this length.', 50)),
            ('min_words', '--min-words', "value",
             _int_prop('Flag pages below this word count.', 150)),
            ('max_url', '--max-url', "value",
             _int_prop('Flag URLs above this length.', 115)),
            ('stale_days', '--stale-days', "value",
             _int_prop('Flag pages not modified for this many days.', 365)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_taxonomy',
        "module": 'wp_taxonomy_doctor.py',
        "description": (
            'Audit a WordPress terms CSV export for duplicate slugs, '
            'slug collisions, near-duplicate names, category-tag '
            'collisions, empty terms, single-post terms, Uncategorized '
            'in use, orphaned children, self-parent terms, parent '
            'cycles, invalid slugs, whitespace names, deep hierarchies, '
            'missing descriptions, and reserved slugs, plus post checks '
            'with the posts file. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "options": [
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('posts_file', '--posts', 'file',
             _str_prop('Optional posts CSV (post_id, post_title, categories, tags) enabling the over-tagged, over-categorized, and uncategorized-only post checks.')),
            ('taxonomy', '--taxonomy', 'value',
             _str_prop('Audit only one taxonomy, for example post_tag. Default: all.')),
            ('max_tags', '--max-tags', "value",
             _int_prop('Tags per post above which a post counts as over-tagged.', 10)),
            ('max_categories', '--max-categories', "value",
             _int_prop('Categories per post above which a post counts as over-categorized.', 3)),
            ('max_depth', '--max-depth', "value",
             _int_prop('Depth in edges from top-level above which a term counts as too deep.', 3)),
            ('empty_error', '--empty-error', "flag",
             {"type": "boolean", "description": 'Escalate empty terms to errors.', "default": False}),
            ('require_descriptions', '--require-descriptions', "flag",
             {"type": "boolean", "description": 'Escalate missing category descriptions to warnings.', "default": False}),
            ('merge_suggest', '--no-merge-suggest', "no_flag",
             {"type": "boolean", "description": 'Print the merge groups table. Set false to hide the merge groups table.', "default": True}),
        ],
    },
    {
        "name": 'audit_wp_theme',
        "module": 'wp_theme_doctor.py',
        "description": (
            'Audit a WordPress theme inventory CSV export for inactive '
            'themes, stale themes, available updates, missing parent '
            'themes, a lagging tested up to version, a missing fallback '
            'theme, duplicate slugs, themes requiring a newer WordPress, '
            'and premium or custom themes with no update source. Pass the '
            'CSV export contents as csv. Returns the full audit report as '
            'JSON.'
        ),
        "options": [
            ('stale_months', '--stale-months', "value",
             _int_prop('A theme not updated in more than this many months is flagged as stale.', 12)),
            ('wp_version', '--wp-version', "value",
             {"type": "string", "description": 'Installed WordPress version, used for the tested up to and requires checks.', "default": '7.1'}),
            ('allow_inactive', '--allow-inactive', "value",
             _int_prop('Inactive themes allowed beyond the active theme, its parent, and one default fallback theme.', 1)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_wp_user',
        "module": 'wp_user_doctor.py',
        "description": (
            'Audit a WordPress users CSV export for orphaned admins, stale '
            'accounts, the default username admin, multiple roles, and personal '
            'emails on admin accounts. Pass the CSV export contents as csv. '
            'Returns the full audit report as JSON.'
        ),
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('Days without a login before an account counts as stale.', 90)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('max_admins', '--max-admins', "value",
             _int_prop('Maximum administrator accounts before a warning.', 3)),
        ],
    },
    {
        "name": 'audit_xero_invoice',
        "module": 'xero_invoice_doctor.py',
        "description": (
            'Audit a Xero invoices CSV export offline: duplicate numbers, '
            'PAID invoices with an AmountDue, AUTHORISED invoices with '
            'nothing due, AmountPaid plus AmountDue not matching Total, '
            'overdue aging, stale drafts, voided balances and currency '
            'mixing. Pass the CSV export contents as csv. Returns the full '
            'audit report as JSON.'
        ),
        "fixed_args": ["--fail-on", "never"],
        "options": [
            ('as_of', '--as-of', "value",
             _str_prop('Date overdue, stale and future checks are measured against, as YYYY-MM-DD. Default: today.')),
            ('tolerance', '--tolerance', "value",
             _num_prop('Allowed rounding gap for money checks.', 0.01)),
            ('stale_days', '--stale-days', "value",
             _int_prop('Flag DRAFT and SUBMITTED invoices older than this many days.', 30)),
            ('concentration_threshold', '--concentration-threshold', "value",
             _num_prop('Flag one contact owing more than this percent of the open balance.', 50)),
            ('reference_threshold', '--reference-threshold', "value",
             _num_prop('Flag the file when more than this percent of invoices have no reference.', 50)),
            ('currency', '--currency', "value",
             _str_prop('Expected currency, for example NZD; invoices in another currency are errors.')),
            ('verbose', '--verbose', "flag",
             {"type": "boolean", "description": 'Show every finding, not just examples.', "default": False}),
            ('max_examples', '--max-examples', "value",
             _int_prop('Example findings per check code in text mode.', 3)),
        ],
    },
    {
        "name": 'audit_zendesk_csat',
        "module": 'zendesk_csat_doctor.py',
        "description": (
            'Audit a Zendesk satisfaction-ratings CSV export for CSAT '
            'problems: invalid scores, duplicate ratings, low CSAT or '
            'response rate, agent outliers, and bad ratings with no '
            'comment, reason, or follow-up. Pass the CSV export contents '
            'as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
            ('min_ratings', '--min-ratings', "value",
             _int_prop('Fewer than this many rated tickets is a small sample.', 10)),
            ('csat_warn', '--csat-warn', "value",
             _num_prop('Warn when team CSAT is below this percent.', 85)),
            ('csat_error', '--csat-error', "value",
             _num_prop('Error when team CSAT is below this percent.', 70)),
            ('response_warn', '--response-warn', "value",
             _num_prop('Warn when the response rate is below this percent.', 20)),
            ('response_error', '--response-error', "value",
             _num_prop('Error when the response rate is below this percent.', 10)),
            ('agent_min', '--agent-min', "value",
             _int_prop('An assignee needs at least this many rated tickets to be an outlier.', 10)),
            ('agent_gap', '--agent-gap', "value",
             _num_prop('An assignee this many CSAT points below the team is an outlier.', 15)),
            ('bad_comment_warn', '--bad-comment-warn', "value",
             _num_prop('Warn when more than this percent of bad ratings have no comment.', 50)),
            ('group_by', '--group-by', "value",
             {"type": "string", "enum": ["assignee", "group", "channel", "tag"],
              "description": 'Field the group-concentration check groups by.',
              "default": 'assignee'}),
            ('tickets_file', '--tickets', 'file',
             _str_prop('Optional tickets CSV (ticket_id, status, last_reply_at, reopened_at) for the bad-no-followup check.')),
            ('scale_map', '--scale-map', 'value',
             _str_prop('Map numeric scores, for example 1-3:bad,4-5:good.')),
        ],
    },
    {
        "name": 'audit_zendesk_field',
        "module": 'zendesk_field_doctor.py',
        "description": (
            'Audit a Zendesk ticket fields CSV export for dead, duplicate, '
            'misconfigured, and over-required fields. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('min_fill', '--min-fill', "value",
             _num_prop('A field filled on less than this percent of sampled tickets is low fill.', 5)),
            ('max_required', '--max-required', "value",
             _int_prop('A form with more required-to-solve fields than this is over the limit.', 2)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_zendesk_group',
        "module": 'zendesk_group_doctor.py',
        "description": (
            'Audit a Zendesk groups CSV export for dead, idle, '
            'duplicated, and single-agent groups: groups with zero or '
            'no active agents, groups with no tickets inside the idle '
            'window, duplicate names, groups with no description, no '
            'default group, agents in no group or too many groups, and '
            'stale groups. Pass the CSV export contents as csv. Returns '
            'the full audit report as JSON.'
        ),
        "options": [
            ('idle_days', '--idle-days', "value",
             _int_prop('A group with no tickets for more than this many days is idle.', 90)),
            ('stale_days', '--stale-days', "value",
             _int_prop('A group not updated for more than this many days is stale.', 365)),
            ('max_groups', '--max-groups', "value",
             _int_prop('An agent in more groups than this is spread too thin.', 5)),
            ('agents_file', '--agents-file', 'file',
             _str_prop('Text file listing the agents that currently exist, one per line.')),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_zendesk_macro',
        "module": 'zendesk_macro_doctor.py',
        "description": (
            'Audit a Zendesk macros CSV export for unused, duplicated, and stale '
            'macros. Pass the CSV export contents as csv. Returns the full audit '
            'report as JSON.'
        ),
        "options": [
            ('prices_file', '--prices-file', 'file',
             _str_prop('CSV of current prices (product,price) used to flag macros quoting an old price.')),
            ('dead_domains_file', '--dead-domains-file', 'file',
             _str_prop('Text file with one dead domain per line, used to flag macros linking to a dead domain.')),
            ('deleted_file', '--deleted-file', 'file',
             _str_prop('Text file with one deleted group or agent name per line, used to flag macros assigning to a deleted group or agent.')),
            ('unused_days', '--unused-days', "value",
             _int_prop('A macro last used more than this many days ago is unused.', 90)),
            ('min_uses', '--min-uses', "value",
             _int_prop('A macro used fewer times than this is low use.', 5)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_zendesk_ticket',
        "module": 'zendesk_ticket_doctor.py',
        "description": (
            'Audit a Zendesk tickets CSV export for unassigned, '
            'unreplied, reopened, and stuck tickets: tickets with no '
            'assignee, no first public reply past the target, solved '
            'with no agent reply, reopened after being solved, stuck in '
            'pending, solved but not closed, duplicate tickets, and '
            'empty or placeholder subjects. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('first_reply_hours', '--first-reply-hours', "value",
             _int_prop('A ticket with no first public reply more than this many hours after creation is late.', 4)),
            ('pending_days', '--pending-days', "value",
             _int_prop('A ticket pending, or open with no agent reply, for more than this many days is stuck.', 7)),
            ('stale_days', '--stale-days', "value",
             _int_prop('A ticket solved for more than this many days without being closed is stale.', 30)),
            ('dup_days', '--dup-days', "value",
             _int_prop('Two tickets from the same requester with the same subject within this many days are duplicates.', 7)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_zendesk_trigger',
        "module": 'zendesk_trigger_doctor.py',
        "description": (
            'Audit a Zendesk triggers and automations CSV export for dead, '
            'impossible, looping, and duplicated rules. Pass the CSV export '
            'contents as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('deleted_file', '--deleted-file', 'file',
             _str_prop('Text file with one deleted custom field or group name per line, used to flag rules referencing a deleted field or group.')),
            ('idle_days', '--idle-days', "value",
             _int_prop('A rule last fired more than this many days ago is idle.', 90)),
            ('min_fires', '--min-fires', "value",
             _int_prop('A rule fired fewer times than this is low fires.', 1)),
            ('max_actions', '--max-actions', "value",
             _int_prop('A rule with more actions than this has too many actions.', 5)),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_zendesk_user',
        "module": 'zendesk_user_doctor.py',
        "description": (
            'Audit a Zendesk end-user CSV export for duplicate users, unverified '
            'emails, suspended users with open tickets, and users with no '
            'tickets. Pass the CSV export contents as csv. Returns the full audit '
            'report as JSON.'
        ),
        "options": [
            ('stale_days', '--stale-days', "value",
             _int_prop('A user with no tickets older than this many days counts as abandoned.', 90)),
            ('unverified_error', '--unverified-error', "flag",
             {"type": "boolean", "description": 'Treat every unverified email as an error, not just ones with open tickets.', "default": False}),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
    {
        "name": 'audit_zendesk_view',
        "module": 'zendesk_view_doctor.py',
        "description": (
            'Audit a Zendesk views CSV export for dead, duplicate, '
            'impossible, and oversized views. Pass the CSV export contents '
            'as csv. Returns the full audit report as JSON.'
        ),
        "options": [
            ('idle_days', '--idle-days', "value",
             _int_prop('A view last used more than this many days ago is idle.', 180)),
            ('max_tickets', '--max-tickets', "value",
             _int_prop('A view returning more tickets than this is oversized.', 1000)),
            ('groups_file', '--groups-file', 'file',
             _str_prop('Text file listing the groups that currently exist, one per line.')),
            ('fields_file', '--fields-file', 'file',
             _str_prop('Text file listing the fields that currently exist, one per line.')),
            ('departed_agents_file', '--departed-agents', 'file',
             _str_prop('Text file listing agents who have left, one per line.')),
            ('as_of', '--as-of', "value", dict(_AS_OF_PROP)),
        ],
    },
]

TOOL_MAP = {tool["name"]: tool for tool in TOOLS}


def tool_listing():
    """Build the tools/list result entries."""
    listing = []
    for tool in TOOLS:
        properties = {"csv": dict(_CSV_PROP)}
        for prop_name, _flag, _kind, schema in tool["options"]:
            properties[prop_name] = dict(schema)
        listing.append({
            "name": tool["name"],
            "description": tool["description"],
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": ["csv"] + tool.get("required_extra", []),
                "additionalProperties": False,
            },
        })
    return listing


# ---------------------------------------------------------------------------
# Argument validation.
# ---------------------------------------------------------------------------

class InvalidParams(Exception):
    """Raised when a tools/call request has malformed parameters."""


def _validate_value(tool_name, prop_name, schema, value):
    kind = schema.get("type")
    if kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidParams(
                "%s: property %r must be an integer" % (tool_name, prop_name))
    elif kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidParams(
                "%s: property %r must be a number" % (tool_name, prop_name))
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise InvalidParams(
                "%s: property %r must be a boolean" % (tool_name, prop_name))
    elif kind == "string":
        if not isinstance(value, str):
            raise InvalidParams(
                "%s: property %r must be a string" % (tool_name, prop_name))
    elif kind == "array":
        if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value):
            raise InvalidParams(
                "%s: property %r must be an array of strings"
                % (tool_name, prop_name))
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidParams(
            "%s: property %r must be one of %r"
            % (tool_name, prop_name, schema["enum"]))


def validate_arguments(tool, arguments):
    """Validate tools/call arguments against the tool schema."""
    if not isinstance(arguments, dict):
        raise InvalidParams("arguments must be an object")
    known = {"csv"}
    for prop_name, _flag, _kind, _schema in tool["options"]:
        known.add(prop_name)
    for key in arguments:
        if key not in known:
            raise InvalidParams(
                "%s: unknown property %r" % (tool["name"], key))
    if "csv" not in arguments:
        raise InvalidParams("%s: missing required property 'csv'"
                            % tool["name"])
    for prop_name in tool.get("required_extra", []):
        if prop_name not in arguments:
            raise InvalidParams(
                "%s: missing required property %r"
                % (tool["name"], prop_name))
    if not isinstance(arguments["csv"], str):
        raise InvalidParams("%s: property 'csv' must be a string"
                            % tool["name"])
    schemas = {prop_name: schema
               for prop_name, _flag, _kind, schema in tool["options"]}
    for key, value in arguments.items():
        if key in schemas:
            _validate_value(tool["name"], key, schemas[key], value)


# ---------------------------------------------------------------------------
# Running a vendored CLI.
# ---------------------------------------------------------------------------

def _format_number(value):
    """Format a JSON number the way the CLI would print it as an argument."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def run_audit(tool, arguments):
    """Run the vendored CLI for a tool. Returns (report, error_text)."""
    module_path = os.path.join(TOOLS_DIR, tool["module"])
    tmp_paths = []
    try:
        with tempfile.NamedTemporaryFile(
                "w", suffix=".csv", prefix="doctor-mcp-",
                delete=False, encoding="utf-8", newline="") as handle:
            handle.write(arguments["csv"])
            csv_path = handle.name
        tmp_paths.append(csv_path)
        command = [sys.executable, module_path, csv_path, "--json"]
        command += tool.get("fixed_args", [])
        for prop_name, flag, kind, _schema in tool["options"]:
            if prop_name not in arguments:
                continue
            value = arguments[prop_name]
            if kind == "repeat_value":
                for item in value:
                    command += [flag, str(item)]
            elif kind == "flag":
                if value:
                    command += [flag]
            elif kind == "no_flag":
                if not value:
                    command += [flag]
            elif kind in ("users_file", "file"):
                with tempfile.NamedTemporaryFile(
                        "w", suffix=".csv", prefix="doctor-mcp-users-",
                        delete=False, encoding="utf-8",
                        newline="") as handle:
                    handle.write(value)
                    users_path = handle.name
                tmp_paths.append(users_path)
                command += [flag, users_path]
            elif kind == "positional_file":
                with tempfile.NamedTemporaryFile(
                        "w", suffix=".csv", prefix="doctor-mcp-extra-",
                        delete=False, encoding="utf-8",
                        newline="") as handle:
                    handle.write(value)
                    extra_path = handle.name
                tmp_paths.append(extra_path)
                command += [extra_path]
            elif isinstance(value, (int, float)) and not isinstance(
                    value, bool):
                command += [flag, _format_number(value)]
            else:
                command += [flag, str(value)]
        proc = subprocess.run(
            command, capture_output=True, text=True, timeout=120)
    finally:
        for path in tmp_paths:
            try:
                os.unlink(path)
            except OSError:
                pass
    if proc.returncode != 0:
        message = (proc.stderr or "").strip() or (proc.stdout or "").strip()
        if message.startswith("error:"):
            message = message[len("error:"):].strip()
        if not message:
            message = "the audit tool exited with code %d" % proc.returncode
        return None, message
    try:
        report = json.loads(proc.stdout)
    except ValueError:
        return None, "the audit tool did not return valid JSON"
    return report, None


# ---------------------------------------------------------------------------
# JSON-RPC plumbing.
# ---------------------------------------------------------------------------

def log(message):
    sys.stderr.write("doctor-mcp: %s\n" % message)
    sys.stderr.flush()


def send(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def send_result(request_id, result):
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


def send_error(request_id, code, message):
    send({"jsonrpc": "2.0", "id": request_id,
          "error": {"code": code, "message": message}})


def handle_initialize(request_id, params):
    version = DEFAULT_PROTOCOL_VERSION
    if isinstance(params, dict):
        requested = params.get("protocolVersion")
        if requested in SUPPORTED_PROTOCOL_VERSIONS:
            version = requested
    send_result(request_id, {
        "protocolVersion": version,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
    })


def handle_tools_call(request_id, params):
    if not isinstance(params, dict):
        send_error(request_id, -32602, "params must be an object")
        return
    name = params.get("name")
    if not isinstance(name, str) or name not in TOOL_MAP:
        send_error(request_id, -32602, "unknown tool: %r" % (name,))
        return
    tool = TOOL_MAP[name]
    arguments = params.get("arguments", {})
    try:
        validate_arguments(tool, arguments)
    except InvalidParams as exc:
        send_error(request_id, -32602, str(exc))
        return
    report, error_text = run_audit(tool, arguments)
    if error_text is not None:
        send_result(request_id, {
            "content": [{"type": "text", "text": error_text}],
            "isError": True,
        })
        return
    send_result(request_id, {
        "content": [{"type": "text",
                     "text": json.dumps(report, indent=2)}],
        "structuredContent": report,
        "isError": False,
    })


def handle_request(message):
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params")
    if method == "initialize":
        handle_initialize(request_id, params)
    elif method == "ping":
        send_result(request_id, {})
    elif method == "tools/list":
        send_result(request_id, {"tools": tool_listing()})
    elif method == "tools/call":
        handle_tools_call(request_id, params)
    elif request_id is not None:
        send_error(request_id, -32601, "method not found: %s" % (method,))


def main():
    log("starting (version %s)" % SERVER_VERSION)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            log("ignoring a line that is not valid JSON")
            continue
        if not isinstance(message, dict) or "method" not in message:
            # Notifications carry no id and never get a response. Any
            # other malformed frame is ignored the same way.
            continue
        try:
            handle_request(message)
        except Exception as exc:  # keep the server alive on bad input
            log("error handling %s: %s" % (message.get("method"), exc))
            if message.get("id") is not None:
                send_error(message["id"], -32603, "internal error: %s" % exc)
    log("stdin closed, exiting")
    return 0


if __name__ == "__main__":
    sys.exit(main())
