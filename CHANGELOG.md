# Changelog

## 1.9.0 - 2026-12-26

- Four new audit tools, for ninety-seven in total, each wrapping a
  vendored doctor CLI published on GitHub on 2026-12-24 and
  2026-12-25 and vendored byte-identical from its live repo head
  (see VENDORED.md): `audit_clickup_task`, `audit_linear_issue`,
  `audit_trello_board`, and `audit_typeform_response`.
- Tool options mirror each CLI's flags. File-output, output-format,
  and exit-code flags (`--out`, `--format`, `--json`, `--check`,
  `--strict`, `--version`) remain unexposed, as does the `--fail-on`
  exit-code gate; the server always passes `--fail-on never` to all
  four CLIs, which exit 1 on errors by default, so a completed audit
  returns its report.
- Every previously vendored engine was checked against its live repo
  head on 2026-12-26 and matched, so no contributor merge needed
  refreshing in this release.
- Test suite extended: every new tool is compared against its
  vendored CLI on its sample file, so all ninety-seven tools are
  covered.

## 1.8.0 - 2026-12-23

- Six new audit tools, for ninety-three in total, each wrapping a
  vendored doctor CLI published on GitHub on 2026-12-22 and
  2026-12-23 and vendored byte-identical from its live repo head
  (see VENDORED.md): `audit_asana_task`,
  `audit_calendly_booking`, `audit_eventbrite_attendee`,
  `audit_paypal_transaction`, `audit_square_payment`, and
  `audit_toggl_timesheet`.
- Tool options mirror each CLI's flags. File-output, output-format,
  and exit-code flags (`--out`, `--format`, `--json`, `--check`,
  `--strict`, `--version`) remain unexposed, as does the `--fail-on`
  exit-code gate; the server always passes `--fail-on never` to all
  six CLIs, which exit 1 on errors by default, so a completed audit
  returns its report. The repeatable Eventbrite `--ticket-price`
  flag is exposed as the `ticket_prices` array of NAME=PRICE
  strings.
- The carrier-safety engine was refreshed byte-identical from its
  live head, picking up the merged contributor `--crashes-limit`
  option, now exposed as `crashes_limit`. The livechat-rating head
  was refreshed with its engine unchanged. Every other vendored
  engine was checked against its live repo head on 2026-12-23 and
  matched.
- Test suite extended: every new tool is compared against its
  vendored CLI on its sample file, so all ninety-three tools are
  covered.

## 1.7.0 - 2026-12-20

- Ten new audit tools, for eighty-seven in total, each wrapping a
  vendored doctor CLI published on GitHub between 2026-12-16 and
  2026-12-20 and vendored byte-identical from its local source copy
  (see VENDORED.md): `audit_amazon_settlement`,
  `audit_gorgias_ticket`, `audit_hubspot_contact`,
  `audit_intercom_fin`, `audit_jira_issue`,
  `audit_mailchimp_audience`, `audit_pipedrive_deal`,
  `audit_quickbooks_invoice`, `audit_salesforce_lead`, and
  `audit_xero_invoice`.
- Tool options mirror each CLI's flags. File-output, output-format,
  and exit-code flags (`--out`, `--format`, `--json`, `--check`,
  `--strict`, `--version`) remain unexposed, as does the `--fail-on`
  exit-code gate; the server always passes `--fail-on never` to all
  ten CLIs, which exit 1 on errors by default, so a completed audit
  returns its report. The file-writing `--cleanup-out` /
  `--suppress-out` flags (hubspot-contact-doctor,
  mailchimp-audience-doctor, salesforce-lead-doctor) and
  `--review-out` / `--follow-up-out` flags (intercom-fin-doctor) are
  also unexposed; the cleanup and review candidate counts are
  already in the JSON report.
- Eleven existing engines refreshed byte-identical from live repo
  heads, picking up merged contributor fixes.
- Test suite extended: every new tool is compared against its
  vendored CLI on its sample file, so all eighty-seven tools are
  covered. The amazon-settlement, gorgias-ticket, jira-issue, and
  pipedrive-deal comparisons ignore only the report's `as_of` field,
  which those CLIs stamp with the current time.

## 1.6.0 - 2026-12-15

- Two new audit tools, for seventy-seven in total, each wrapping a
  vendored doctor CLI published on GitHub on 2026-12-15 and vendored
  byte-identical from its live repo head (see VENDORED.md):
  `audit_google_ads_spend` and `audit_klaviyo_list`.
- Tool options mirror each CLI's flags. File-output, output-format,
  and exit-code flags (`--out`, `--format`, `--json`, `--check`,
  `--strict`, `--version`) remain unexposed, as does the `--fail-on`
  exit-code gate; the server always passes `--fail-on never` to both
  CLIs, which exit 1 on errors by default, so a completed audit
  returns its report. The file-writing `--negatives-out`
  (google-ads-spend-doctor) and `--suppress-out`
  (klaviyo-list-doctor) flags are also unexposed; the suggested
  negative keywords and suppression candidate counts are already in
  the JSON report.
- Test suite extended: both new tools are compared against their
  vendored CLIs on their sample files, so all seventy-seven tools
  are covered.

## 1.5.0 - 2026-12-14

- Two new audit tools, for seventy-five in total, each wrapping a
  vendored doctor CLI published on GitHub on 2026-12-14 and vendored
  byte-identical from its live repo head (see VENDORED.md):
  `audit_ifta_fuel` and `audit_stripe_payout`.
- `audit_ifta_fuel` is the first tool whose CLI takes two input
  files: the mileage CSV is passed as `csv` and the fuel purchase
  CSV as the required `fuel_csv` property, written to a temporary
  file and passed as the second positional argument.
- Tool options mirror each CLI's flags. File-output, output-format,
  and exit-code flags (`--out`, `--format`, `--json`, `--check`,
  `--strict`, `--version`) remain unexposed, as does the `--fail-on`
  exit-code gate; the server always passes `--fail-on never` to both
  CLIs, which exit 1 on errors by default, so a completed audit
  returns its report.
- Test suite extended: both new tools are compared against their
  vendored CLIs on their sample files, so all seventy-five tools are
  covered.

## 1.4.0 - 2026-12-13

- Four new audit tools, for seventy-three in total, each wrapping a
  vendored doctor CLI published on GitHub on 2026-12-13 and vendored
  from a fresh clone of its live repo head (see VENDORED.md):
  `audit_etsy_listing`, `audit_freshdesk_ticket`,
  `audit_shopify_customer`, and `audit_shopify_order`.
- Tool options mirror each CLI's flags. File-output and exit-code
  flags (`--out`, `--check`, `--strict`) remain unexposed, as do the
  `--format` output selector on shopify-order, etsy-listing, and
  shopify-customer and the `--fail-on` exit-code gate on all four;
  the server always passes `--fail-on never` to these four CLIs,
  which exit 1 on errors by default, so a completed audit returns
  its report.
- Test suite extended: every new tool is compared against its
  vendored CLI on its sample file, so all seventy-three tools are
  covered. The freshdesk-ticket comparison ignores only the report's
  `as_of` field, which the CLI stamps with the current time.

## 1.3.0 - 2026-12-11

- Eight new audit tools, for sixty-nine in total, each wrapping a
  vendored doctor CLI published on GitHub on 2026-12-11 and vendored
  from a fresh clone of its live repo head (see VENDORED.md):
  `audit_merchant_feed`, `audit_shopify_product`, `audit_wp_database`,
  `audit_wp_login`, `audit_wp_taxonomy`, `audit_zendesk_csat`,
  `audit_zendesk_group`, and `audit_zendesk_ticket`.
- Tool options mirror each CLI's flags, including the secondary file
  inputs (the wp-database active plugins file, the wp-login users
  file, the wp-taxonomy posts file, the zendesk-csat tickets file,
  and the zendesk-group agents file), passed as file contents, and
  the default-on boolean checks (merchant-feed apparel and shipping
  checks, wp-taxonomy merge suggestions) as boolean properties that
  pass the `--no-...` form when set to false. File-output and
  exit-code flags (`--out`, `--check`, `--strict`) remain unexposed,
  as do the merchant-feed and shopify-product `--format` output
  selector and `--fail-on` exit-code gate; the server always passes
  `--fail-on never` to those two CLIs, which exit 1 on errors by
  default, so a completed audit returns its report.
- Test suite extended: every new tool is compared against its
  vendored CLI on its sample file, so all sixty-nine tools are
  covered. The shopify-product, wp-taxonomy, and zendesk-csat
  comparisons ignore only the report's `file` field, and the
  merchant-feed comparison only `summary.file`, which embed the
  input path the server necessarily runs as a temporary file.

## 1.2.0 - 2026-12-11

- Ten new audit tools, for sixty-one in total, each wrapping a vendored
  doctor CLI published on GitHub on 2026-12-11 and vendored from a fresh
  clone of its live repo head (see VENDORED.md):
  `audit_broker_quickpay`, `audit_livechat_rating`,
  `audit_support_handoff`, `audit_woo_webhook`, `audit_wp_autoload`,
  `audit_wp_revision`, `audit_wp_theme`, `audit_zendesk_field`,
  `audit_zendesk_trigger`, and `audit_zendesk_view`.
- Tool options mirror each CLI's flags, including the secondary file
  inputs (the woo-webhook orders file, the wp-autoload active plugins
  file, the zendesk-trigger deleted file, and the zendesk-view groups,
  fields, and departed agents files), passed as file contents.
  File-output and exit-code flags (`--out`, `--check`, `--strict`)
  remain unexposed.
- Test suite extended: every new tool is compared against its vendored
  CLI on its sample CSV, so all sixty-one tools are covered. The
  woo-webhook-doctor comparison ignores only the report's `source`
  field, which embeds the input path the server necessarily runs as a
  temporary file.

## 1.1.0 - 2026-12-08

- Forty-three new audit tools, for fifty-one in total, each wrapping a
  vendored doctor CLI verified as published on GitHub and refreshed
  from its live repo head (see VENDORED.md):
  `audit_broker_credit`, `audit_carrier_insurance`,
  `audit_carrier_onboarding`, `audit_chat_transcript`,
  `audit_csv_data`, `audit_dispatch_schedule`,
  `audit_driver_qualification`, `audit_fuel_card`, `audit_fuel_tax`,
  `audit_load_board`, `audit_support_agent`, `audit_support_csat`,
  `audit_support_escalation`, `audit_support_knowledge`,
  `audit_ticket_tag`, `audit_truck_detention`,
  `audit_truck_inspection`, `audit_truck_maintenance`,
  `audit_truck_toll`, `audit_woo_abandoned_cart`, `audit_woo_coupon`,
  `audit_woo_customer`, `audit_woo_inventory`, `audit_woo_order`,
  `audit_woo_payment`, `audit_woo_product`, `audit_woo_refund`,
  `audit_woo_shipping`, `audit_woo_subscription`, `audit_woo_tax`,
  `audit_woo_variation`, `audit_wp_comment`, `audit_wp_form`,
  `audit_wp_media`, `audit_wp_multisite`, `audit_wp_plugin_audit`,
  `audit_wp_post`, `audit_wp_post_schedule`, `audit_wp_redirect`,
  `audit_wp_seo`, `audit_wp_user`, `audit_zendesk_macro`, and
  `audit_zendesk_user`.
- Tool options now also cover boolean CLI flags (for example
  `--hazmat` on carrier-insurance-doctor and `--unverified-error` on
  zendesk-user-doctor) and secondary file inputs (for example the
  truck-toll-doctor cap, loads, out-of-service, and states files),
  passed as file contents the same way as the organizations users
  file. File-output and exit-code flags (`--out`, `--check`,
  `--strict`, `--table-out`) remain unexposed.
- Test suite extended: every new tool is compared against its
  vendored CLI on its sample CSV. The csv-data-doctor comparison
  ignores only the report's `file` field, which embeds the input
  path the server necessarily runs as a temporary file.

## 1.0.0 - 2026-12-08

Initial release.

- Zero-dependency MCP server (`doctor_mcp.py`, Python 3.10+ standard
  library only) speaking newline-delimited JSON-RPC 2.0 over stdio.
- Eight audit tools wrapping the vendored doctor CLIs in `tools/`:
  `audit_carrier_safety`, `audit_support_queue`, `audit_zendesk_sla`,
  `audit_zendesk_organizations`, `audit_truck_hos`,
  `audit_woo_attributes`, `audit_woo_reviews`, and `audit_wp_roles`.
- Tool inputs mirror each CLI's flags (thresholds, `--as-of` dates, and
  filters such as the Zendesk SLA group filter and the organizations
  users file). File-output and exit-code flags (`--out`, `--check`,
  `--strict`) are deliberately not exposed.
- Reports are returned as pretty-printed JSON text plus
  `structuredContent`. Malformed input returns a tool error carrying
  the CLI's own message.
- End-to-end test suite that spawns the server and compares every
  tool's output against the vendored CLIs run directly.
