# doctor-mcp

mcp-name: io.github.aamirtechs/doctor-mcp

An MCP (Model Context Protocol) server that exposes ninety-seven data
audit tools to AI agents: carrier safety, insurance, and onboarding,
broker credit and quick pay, support queues, agents, CSAT, escalations,
handoffs, and knowledge bases, Zendesk SLAs, organizations, macros,
users, groups, tickets, CSAT ratings, ticket fields, triggers, and
views, truck hours of service, detention, inspections, maintenance,
tolls, fuel cards, and IFTA fuel tax, load boards and dispatch
schedules, driver qualification files, chat transcripts and LiveChat
ratings, generic CSV profiling, WooCommerce attributes, reviews,
carts, coupons, customers, inventory, orders, payments, products,
refunds, shipping, subscriptions, tax, variations, and webhooks,
Shopify products, orders, and customers, Etsy listings,
Freshdesk tickets, Gorgias tickets, Intercom Fin conversations, Stripe payouts, IFTA mileage and fuel, Google Ads spend, Klaviyo lists, Mailchimp audiences, HubSpot contacts, Salesforce leads, Pipedrive deals, Jira issues, QuickBooks and Xero invoices, Amazon settlements, PayPal transactions, Square payments, Calendly bookings, Eventbrite attendees, Toggl timesheets, Asana tasks, Linear issues, Typeform responses, ClickUp tasks, Trello boards, Google Merchant Center feeds, and WordPress roles,
plugins, posts, post schedules, comments, forms, media, multisite
users, redirects, SEO, users, autoloaded options, revisions, themes,
database tables, login activity, and taxonomies. Each tool takes the
contents of a CSV export, runs a proven audit engine on it, and returns
a structured JSON report of everything wrong with the data.

Zero dependencies. Python 3.10 or newer, standard library only. The
server runs entirely on your machine: no network calls, no telemetry,
no data leaves the process except the report your agent asked for.

## Tools

| Tool | What it audits |
| --- | --- |
| `audit_carrier_safety` | A motor carrier safety snapshot CSV against FMCSA intervention thresholds and broker vetting rules. |
| `audit_support_queue` | An open support queue snapshot CSV for old, unassigned, stuck, breached, and overloaded tickets. |
| `audit_zendesk_sla` | A Zendesk SLA export CSV for breaches, near misses, and tickets with no SLA coverage. |
| `audit_zendesk_organizations` | A Zendesk organizations CSV export for dead, idle, duplicated, and unmapped organizations. |
| `audit_truck_hos` | An ELD duty-status CSV export against the FMCSA hours of service rules in 49 CFR Part 395. |
| `audit_woo_attributes` | A WooCommerce product attributes CSV export for duplicate, inconsistent, and empty terms. |
| `audit_woo_reviews` | A WooCommerce product reviews CSV export for unanswered negative reviews and fake-review patterns. |
| `audit_wp_roles` | A WordPress roles CSV export for dangerous capabilities, drift from core defaults, and stale roles. |
| `audit_amazon_settlement` | Audit an Amazon Seller Central settlement report (flat file V2, TSV or CSV) offline for totals that do not add up, duplicate lines, over refunds, fee rate outliers, reserve holds, and repeated small adjustment leaks. |
| `audit_asana_task` | Audit an Asana project CSV export offline for overdue, unassigned, stale and very old open tasks, duplicate task ids and names, orphaned subtasks, blocked-by errors, and date and section contradictions. |
| `audit_broker_credit` | Audit a broker payment history CSV export for slow pay, overdue invoices, and concentration risk. |
| `audit_broker_quickpay` | Audit a broker payment and quick-pay CSV export for quick-pay fees above a cap, loads where quick pay cost more than factoring, invoices paid after standard terms with no quick pay, duplicate payments, quick-pay fees on factored invoices, and bad data. |
| `audit_calendly_booking` | Audit a Calendly invitee CSV export offline for double bookings, missing buffers, cancellations that never rebooked, reschedule loops, invitee timezone no-show risk, blank intake answers, and bookings outside working hours. |
| `audit_carrier_insurance` | Audit a carrier insurance certificates CSV export against the FMCSA minimums and broker vetting standards: liability below the floor for the operation type, cargo below the broker standard, expired and soon-expiring policies, missing cargo cover, duplicate certificates, and bad data. |
| `audit_carrier_onboarding` | Audit a carrier onboarding packet CSV export for missing documents, expired or low-limit insurance, inactive FMCSA authority, and duplicate MC numbers. |
| `audit_clickup_task` | Audit a ClickUp task CSV export offline for overdue, unassigned, stale and very old open tasks, duplicate task ids and names, missing priorities, time overruns, orphaned subtasks, and tag case variants. |
| `audit_chat_transcript` | Audit a LiveChat or support chat transcript CSV export. |
| `audit_csv_data` | Profile a CSV file: missing values, types, numeric stats, duplicates, and shape problems. |
| `audit_dispatch_schedule` | Audit a dispatch schedule CSV export for double-booked drivers and trucks, missed pickup windows, and missing travel gaps. |
| `audit_driver_qualification` | Audit a driver qualification file CSV export for missing DQ file items, expired CDL or medical certificates, a stale MVR, an overdue annual review, a missing road test, and a late previous-employer inquiry. |
| `audit_etsy_listing` | Audit an Etsy listings CSV download offline for unused tag slots, tags over 20 characters, duplicate tags, titles and SKUs, thin titles and descriptions, missing photos, materials and SKUs, copy-pasted tag sets, and sold-out active listings. |
| `audit_eventbrite_attendee` | Audit an Eventbrite attendee CSV export offline for duplicate attendees, refunded or canceled tickets still on the door list, checked-in dead tickets, quantity and price mismatches, typo and disposable emails, capacity overruns, and no-show rate by ticket type. |
| `audit_freshdesk_ticket` | Audit a Freshdesk tickets CSV export for unassigned, unreplied, overdue, reopened, and stuck tickets. |
| `audit_gorgias_ticket` | Audit a Gorgias tickets CSV export for unassigned, unreplied, stale, snoozed-forever, duplicated, and unhappy-but-closed tickets. |
| `audit_google_ads_spend` | Audit a Google Ads search terms, keyword or campaign CSV export offline: zero-conversion spend ranked by waste, high cost per conversion, duplicate keywords, broad match waste, low quality scores, paused rows still spending, segment waste and tracking errors, plus a suggested negative keyword list. |
| `audit_hubspot_contact` | Audit a HubSpot contacts CSV export offline: invalid and mistyped addresses, duplicates by email and phone, missing name, company, owner and phone, lifecycle and lead status contradictions, opted-out contacts in a mailable export, never-engaged and stale contacts, and role, disposable and free-mail addresses. |
| `audit_ifta_fuel` | Audit IFTA mileage and fuel CSV exports before the quarterly return: MPG band and outliers, odometer gaps, missing receipt fields, duplicates, reefer fuel, and a per-jurisdiction summary. Takes the mileage CSV as `csv` and the fuel CSV as `fuel_csv`. |
| `audit_intercom_fin` | Audit an Intercom conversations CSV export offline, with a focus on Fin: resolutions the customer rated badly, reopened or marked not helpful, dropped escalations, resolutions with no source, stale and unassigned open work, CSAT contradictions, duplicates and bad dates. |
| `audit_fuel_card` | Audit a fuel card transactions CSV export for fraud and billing patterns: over-tank fills, duplicate fills, odometer regression, implausible MPG, off- hours fills, non-fuel purchases, price mismatches, and shared cards. |
| `audit_fuel_tax` | Audit a quarterly IFTA fuel tax records CSV export for audit triggers before the return goes in. |
| `audit_jira_issue` | Audit a Jira issues CSV export for done issues with no resolution, overdue and stale open issues, unassigned high priority work, missing story points, and backlog contradictions. |
| `audit_klaviyo_list` | Audit a Klaviyo list, segment or profile CSV export offline: invalid and mistyped addresses, duplicates, suppression leakage, missing consent, never-engaged and unengaged profiles, role and disposable addresses, repeated bounces and the active profile bill. |
| `audit_linear_issue` | Audit a Linear issue CSV export offline for stale, unassigned, unestimated, and overdue open issues, duplicate ids and titles, missing priorities, and status, cycle, and date contradictions. |
| `audit_livechat_rating` | Audit a LiveChat chat ratings CSV export for overdue bad-rating follow-ups, bad rating clusters, slow first responses with bad ratings, long unrated chats, and good ratings with complaint comments. |
| `audit_load_board` | Audit a load board CSV export for loads priced below cost per mile, deadhead that pushes the all-in rate below cost, duplicate postings, and stale pickups. |
| `audit_mailchimp_audience` | Audit a Mailchimp audience CSV export offline for status contradictions, consent proof, engagement rot, tag hygiene, duplicates, and cleanup candidates. |
| `audit_merchant_feed` | Audit a Google Merchant Center product feed file (TSV or CSV) for the problems that cause disapprovals or limited eligibility: missing required attributes, duplicate ids, bad GTINs, malformed prices, missing brand or identifiers, invalid availability and condition values, broken links, orphan variant groups, expired offers and sale windows, and apparel rows missing gender, age group, color, or size. |
| `audit_paypal_transaction` | Audit a PayPal activity download CSV offline for gross and fee not adding up to net, duplicate transaction ids, refunds over or matching no original, fee rate outliers, unresolved holds, conversion rate jumps, and repeat chargebacks. |
| `audit_pipedrive_deal` | Audit a Pipedrive deals CSV export offline: rotting deals, missing close dates, probability and stage contradictions, duplicate deals, mixed currencies, and forecast hygiene. |
| `audit_quickbooks_invoice` | Audit a QuickBooks Online invoices CSV export offline: duplicate numbers, line items that do not sum to the total, paid invoices with an open balance, overdue aging, missing customers, due dates and terms, voided balances and currency mixing. |
| `audit_salesforce_lead` | Audit a Salesforce Leads CSV export offline: invalid and mistyped addresses, duplicates by email and phone, missing last name, company, owner, email and phone, converted leads in open statuses, opted-out and do-not-call leads in a working export, never-contacted New leads, stale open leads, and role, disposable and free-mail addresses. |
| `audit_shopify_customer` | Audit a Shopify customers CSV export offline for duplicate emails, marketing consent contradictions, incomplete default addresses, spend and order count contradictions, and bad data. |
| `audit_shopify_order` | Audit a Shopify orders CSV export offline for total and line-sum mismatches, refunds over total, paid orders stuck unfulfilled, status and date contradictions, incomplete shipping addresses, suspect duplicate orders, and bad data. |
| `audit_shopify_product` | Audit a Shopify product CSV export (current or legacy headers) offline, before import, for rows Shopify would skip or reject and silent corruptions it accepts without a word, such as duplicate SKUs and compare-at prices below the price. |
| `audit_square_payment` | Audit a Square transactions CSV offline for net sales, total collected and net total that do not follow from gross, discounts, tax, tip and fees, duplicate payment ids, refunds matching no sale, fee rate outliers, cash rows carrying fees, and deposit batches that will not match the bank line. |
| `audit_stripe_payout` | Audit a Stripe payout reconciliation or balance transaction CSV export offline: net mismatches, payout totals, duplicate ids, oversized refunds, unmatched disputes, fee rate outliers, and rows stuck in the balance. |
| `audit_support_agent` | Audit a support ticket CSV export for agent performance: slow first replies, slow resolutions, reopens, escalations, and CSAT. |
| `audit_support_csat` | Analyze a CSAT survey CSV export: averages, per-agent scores, and follow-up flags. |
| `audit_support_escalation` | Audit a support ticket CSV export for escalation and reopen problems. |
| `audit_support_handoff` | Audit a support ticket transfer log CSV for excessive transfers, group bounces, reopens after handoff, transfers before a first reply, and missing handoff notes. |
| `audit_support_knowledge` | Audit a help center article CSV export for stale articles, zero-view articles, articles with no votes, and articles never updated. |
| `audit_ticket_tag` | Audit a support ticket CSV export for tag hygiene. |
| `audit_toggl_timesheet` | Audit a Toggl Track detailed report CSV offline for overlapping and duplicate entries, forgotten timers, missing project, client, description and tags, weekend and outside-hours work, billable entries with no rate or a wrong amount, and weekly totals over capacity. |
| `audit_trello_board` | Audit a Trello board CSV export offline for overdue, stale, unowned, and unlabeled open cards, duplicate ids and titles, Done-list checklist contradictions, label case variants, archived cards, and WIP-heavy lists. |
| `audit_truck_detention` | Audit a detention billing CSV export for unbilled, underbilled, and underpaid detention. |
| `audit_truck_inspection` | Audit a fleet DVIR and pre-trip inspection CSV export for missed inspections, uncertified defects, and inspection problems. |
| `audit_truck_maintenance` | Audit a fleet maintenance schedule CSV for overdue and missing services. |
| `audit_truck_toll` | Audit a toll transactions CSV export for duplicate charges, tolls with no load, tolls above a per-state cap, tolls with no receipt, tolls on out-of- service days, and tolls in states the fleet never operated in. |
| `audit_typeform_response` | Audit a Typeform responses CSV export offline for duplicate, speeder, partial, and fake responses, email quality problems, hidden field gaps, and score contradictions. |
| `audit_woo_abandoned_cart` | Audit a WooCommerce abandoned carts CSV export for recoverable value and cart problems. |
| `audit_woo_coupon` | Audit a WooCommerce coupons CSV export. |
| `audit_woo_customer` | Audit a WooCommerce customers CSV export for duplicate accounts, zero-order accounts, spam signups, missing billing details, and failed only order histories. |
| `audit_woo_inventory` | Audit a WooCommerce inventory CSV export for stock problems. |
| `audit_woo_order` | Audit a WooCommerce orders CSV export for common data problems. |
| `audit_woo_payment` | Audit a WooCommerce payment attempts CSV export for lost revenue, card-testing bursts, and failing gateways. |
| `audit_woo_product` | Audit a WooCommerce products CSV export for common catalog problems. |
| `audit_woo_refund` | Audit a WooCommerce refunds CSV export. |
| `audit_woo_shipping` | Audit a WooCommerce shipping zones CSV export for configuration mistakes. |
| `audit_woo_subscription` | Audit a WooCommerce Subscriptions CSV export for renewal and billing problems. |
| `audit_woo_tax` | Audit a WooCommerce tax rates CSV export. |
| `audit_woo_variation` | Audit a WooCommerce product variations CSV export for unpriced, mispriced, and duplicated variations. |
| `audit_woo_webhook` | Audit a WooCommerce webhook delivery log CSV export for failed, redirected, duplicated, and missing deliveries. |
| `audit_wp_autoload` | Audit a WordPress wp_options CSV export for autoload bloat: total size over the 800 KB Site Health threshold, single options over 150 KB, orphaned options, expired transients, stale and empty autoloaded options, and duplicate names. |
| `audit_wp_comment` | Audit a WordPress comments CSV export for stale unapproved comments, spam patterns, duplicate comments, comments on old posts, authors with no approved comment, and bad data. |
| `audit_wp_database` | Audit a WordPress database tables CSV export for tables over a size cap, tables with overhead above a cap, MyISAM tables, orphaned tables matching no active plugin, tables with zero rows but size above a cap, tables not optimized in a long time, missing core tables, duplicate table prefixes, and tables whose collation differs from the site default. |
| `audit_wp_form` | Audit a WordPress form submissions CSV export for spam, link drops, too-fast submissions, duplicates, and unanswered genuine leads. |
| `audit_wp_login` | Audit a WordPress login activity CSV export for brute-force bursts, credential stuffing, password spraying, success after failures, failures against unknown usernames, admin logins outside business hours, logins from a new IP, and IPs that kept failing after a lockout. |
| `audit_wp_media` | Audit a WordPress media library CSV export for missing or weak alt text, oversized originals, duplicate files, unused images, and unsupported formats. |
| `audit_wp_multisite` | Audit a WordPress multisite users CSV export for role-less accounts, admin sprawl, and sites with no administrator. |
| `audit_wp_plugin_audit` | Audit a WordPress plugin inventory CSV export for stale and abandoned plugins, inactive plugins still installed, plugins tested only up to an old WordPress version, plugins needing a newer PHP, available updates, low install counts, duplicate slugs, and bad data. |
| `audit_wp_post` | Audit a WordPress posts CSV export for stale and thin posts, missing featured images, excerpts, and categories, duplicate titles and slugs, and stale drafts. |
| `audit_wp_post_schedule` | Audit a WordPress posts CSV export for missed schedules and scheduling problems. |
| `audit_wp_redirect` | Audit a WordPress redirects CSV mapping. |
| `audit_wp_revision` | Audit a WordPress post revisions CSV export for posts over a revision cap, revisions older than a retention window, high revision-to-content ratios, revisions by deleted or unknown users, autosave-only bloat on drafts, and posts with revisions but no published version. |
| `audit_wp_seo` | Audit a WordPress pages CSV export for on-page SEO problems. |
| `audit_wp_taxonomy` | Audit a WordPress terms CSV export for duplicate slugs, slug collisions, near-duplicate names, category-tag collisions, empty terms, single-post terms, Uncategorized in use, orphaned children, self-parent terms, parent cycles, invalid slugs, whitespace names, deep hierarchies, missing descriptions, and reserved slugs, plus post checks with the posts file. |
| `audit_wp_theme` | Audit a WordPress theme inventory CSV export for inactive themes, stale themes, available updates, missing parent themes, a lagging tested up to version, a missing fallback theme, duplicate slugs, themes requiring a newer WordPress, and premium or custom themes with no update source. |
| `audit_wp_user` | Audit a WordPress users CSV export for orphaned admins, stale accounts, the default username admin, multiple roles, and personal emails on admin accounts. |
| `audit_xero_invoice` | Audit a Xero invoices CSV export offline: duplicate numbers, PAID invoices with an AmountDue, AUTHORISED invoices with nothing due, AmountPaid plus AmountDue not matching Total, overdue aging, stale drafts, voided balances and currency mixing. |
| `audit_zendesk_csat` | Audit a Zendesk satisfaction-ratings CSV export for CSAT problems: invalid scores, duplicate ratings, low CSAT or response rate, agent outliers, and bad ratings with no comment, reason, or follow-up. |
| `audit_zendesk_field` | Audit a Zendesk ticket fields CSV export for dead, duplicate, misconfigured, and over-required fields. |
| `audit_zendesk_group` | Audit a Zendesk groups CSV export for dead, idle, duplicated, and single-agent groups: groups with zero or no active agents, groups with no tickets inside the idle window, duplicate names, groups with no description, no default group, agents in no group or too many groups, and stale groups. |
| `audit_zendesk_macro` | Audit a Zendesk macros CSV export for unused, duplicated, and stale macros. |
| `audit_zendesk_ticket` | Audit a Zendesk tickets CSV export for unassigned, unreplied, reopened, and stuck tickets: tickets with no assignee, no first public reply past the target, solved with no agent reply, reopened after being solved, stuck in pending, solved but not closed, duplicate tickets, and empty or placeholder subjects. |
| `audit_zendesk_trigger` | Audit a Zendesk triggers and automations CSV export for dead, impossible, looping, and duplicated rules. |
| `audit_zendesk_user` | Audit a Zendesk end-user CSV export for duplicate users, unverified emails, suspended users with open tickets, and users with no tickets. |
| `audit_zendesk_view` | Audit a Zendesk views CSV export for dead, duplicate, impossible, and oversized views. |

Every tool has one required input, `csv`: the full contents of the CSV
export as a string. Each tool also accepts optional tuning properties
that mirror the underlying CLI's flags (thresholds, date cutoffs, and
filters), documented in the tool's input schema. The report comes back
both as pretty-printed JSON text and as `structuredContent`.

## Install

From PyPI, with pipx or uv:

```bash
pipx install doctor-mcp
# or
uvx doctor-mcp
```

That installs a `doctor-mcp` command that runs the server over stdio.
Point your MCP client at that command, with no arguments.

Or run from a clone, with nothing to install beyond Python itself:

```bash
git clone https://github.com/aamirtechs/doctor-mcp.git
cd doctor-mcp
```

## Run

```bash
python3 doctor_mcp.py
```

The server speaks MCP over stdio and waits for a client; it is not
meant to be run interactively. Configure your MCP client to launch it
as shown below, using the absolute path to your clone.

## Client configuration

### Claude Desktop

Add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "doctor-mcp": {
      "command": "python3",
      "args": ["/absolute/path/to/doctor-mcp/doctor_mcp.py"]
    }
  }
}
```

### VS Code

Add to `.vscode/mcp.json` in your workspace (or your user MCP config):

```json
{
  "servers": {
    "doctor-mcp": {
      "command": "python3",
      "args": ["/absolute/path/to/doctor-mcp/doctor_mcp.py"]
    }
  }
}
```

### Cursor

Add to `~/.cursor/mcp.json` (or a project `.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "doctor-mcp": {
      "command": "python3",
      "args": ["/absolute/path/to/doctor-mcp/doctor_mcp.py"]
    }
  }
}
```

Restart the client after saving. The ninety-seven `audit_*` tools should
appear in its tool list.

## How it works

Each tool wraps one of the doctor CLIs, vendored byte-identically into
the `tools/` directory (see [VENDORED.md](VENDORED.md) for provenance).
On a call, the server:

1. Writes the supplied CSV text to a temporary file.
2. Runs the vendored CLI on it as a subprocess with `--json` plus any
   option flags the caller set.
3. Parses the CLI's JSON report and returns it as the tool result.

The temporary files are deleted as soon as the run finishes. If the CSV
is malformed for that audit (for example a required column is missing),
the CLI exits nonzero and the server returns a tool error carrying the
CLI's own message.

### What is not exposed, and why

The tools return reports to the caller, so anything that writes to a
file or changes process exit behavior stays out of the schemas:

- `--out` (all ninety-seven CLIs): writes the report to a file. The report is
  already the tool result, so there is nothing for it to do here.
- `--json` (all ninety-seven): always on. The server needs the JSON report.
- `--check` and `--strict` (all ninety-seven): exist to make the CLI exit
  nonzero when findings exist. A successful audit is a successful tool
  call here, so they are never passed. (On wp-taxonomy-doctor,
  `--strict` also escalates single-post terms to warnings, so that one
  escalation is not reachable through the tool.)
- `--format` (merchant-feed-doctor, shopify-product-doctor,
  shopify-order-doctor, etsy-listing-doctor, shopify-customer-doctor,
  google-ads-spend-doctor, klaviyo-list-doctor,
  amazon-settlement-doctor, gorgias-ticket-doctor,
  hubspot-contact-doctor, intercom-fin-doctor, jira-issue-doctor,
  mailchimp-audience-doctor, pipedrive-deal-doctor,
  quickbooks-invoice-doctor, salesforce-lead-doctor,
  xero-invoice-doctor, asana-task-doctor,
  calendly-booking-doctor, eventbrite-attendee-doctor,
  paypal-transaction-doctor, square-payment-doctor,
  toggl-timesheet-doctor, clickup-task-doctor,
  linear-issue-doctor, trello-board-doctor,
  typeform-response-doctor):
  the output format selector, the same case as `--json`. JSON is
  always on.
- `--fail-on` (merchant-feed-doctor, shopify-product-doctor,
  shopify-order-doctor, etsy-listing-doctor, shopify-customer-doctor,
  freshdesk-ticket-doctor, ifta-fuel-doctor, stripe-payout-doctor,
  google-ads-spend-doctor, klaviyo-list-doctor,
  amazon-settlement-doctor, gorgias-ticket-doctor,
  hubspot-contact-doctor, intercom-fin-doctor, jira-issue-doctor,
  mailchimp-audience-doctor, pipedrive-deal-doctor,
  quickbooks-invoice-doctor, salesforce-lead-doctor,
  xero-invoice-doctor, asana-task-doctor,
  calendly-booking-doctor, eventbrite-attendee-doctor,
  paypal-transaction-doctor, square-payment-doctor,
  toggl-timesheet-doctor, clickup-task-doctor,
  linear-issue-doctor, trello-board-doctor,
  typeform-response-doctor): the exit-code severity gate, the same case
  as `--check` and `--strict`. These CLIs exit 1 on errors by default,
  so the server always passes `--fail-on never` and a completed audit
  returns its report.
- `--version` (several CLIs): prints the CLI version and exits; not
  an audit option.
- `--breached-out` (zendesk-sla-doctor), `--verdicts-out`
  (carrier-safety-doctor), `--table-out` (woo-variation-doctor),
  `--negatives-out` (google-ads-spend-doctor), `--suppress-out`
  (klaviyo-list-doctor), `--cleanup-out` and its `--suppress-out`
  alias (hubspot-contact-doctor, mailchimp-audience-doctor,
  salesforce-lead-doctor), and `--review-out` and its
  `--follow-up-out` alias (intercom-fin-doctor): write a subset of
  rows to a CSV file, the same file-writing case as `--out`. The
  suggested negative keywords and the cleanup, suppression, and
  review candidate counts are already in the JSON report, so
  nothing is lost by not writing those files.

Every other CLI option is mapped to a tool property with the same
semantics and the same default. Options that are on by default in the
CLI and turned off with a `--no-...` flag (`--apparel-check` and
`--shipping-check` on merchant-feed-doctor, `--merge-suggest` on
wp-taxonomy-doctor) are boolean properties that default to true;
setting one to false passes the `--no-...` form.

## Privacy

Fully local. The server opens no sockets, phones nothing home, and
deletes the temporary CSV files it creates for each call. Your exports
never leave your machine.

## Updating the vendored engines

The audit engines live in their own repos and improve there. To refresh
one, copy the new module from its home repo over the matching file in
`tools/`, update the head commit recorded in
[VENDORED.md](VENDORED.md), and run the tests:

```bash
python3 -m unittest discover -s tests
```

The test suite spawns the server and checks every tool's output
against running the vendored CLI directly, so a bad refresh fails
loudly before you ship it.

## License

MIT. Copyright 2026 Amir Hussain. The vendored engines in `tools/` are
MIT licensed under the same copyright; see their home repos in
[VENDORED.md](VENDORED.md).

## Glama

[![aamirtechs/doctor-mcp MCP server](https://glama.ai/mcp/servers/aamirtechs/doctor-mcp/badges/score.svg)](https://glama.ai/mcp/servers/aamirtechs/doctor-mcp)
