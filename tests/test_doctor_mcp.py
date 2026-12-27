"""End-to-end tests for doctor_mcp.py.

The tests spawn the server as a subprocess and speak newline-delimited
JSON-RPC 2.0 to it over stdio, then compare tool results against running
the vendored CLIs directly with --json.
"""

import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "doctor_mcp.py")
TOOLS_DIR = os.path.join(ROOT, "tools")
REPOS = os.path.expanduser("~/workspace/daily-repos")

# tool name -> (vendored module, sample CSV inside its source repo)
TOOL_SAMPLES = {
    "audit_carrier_safety": (
        "carrier_safety_doctor.py",
        "carrier-safety-doctor/examples/carrier-safety.csv"),
    "audit_support_queue": (
        "support_queue_doctor.py",
        "support-queue-doctor/examples/queue.csv"),
    "audit_zendesk_sla": (
        "zendesk_sla_doctor.py",
        "zendesk-sla-doctor/examples/sample.csv"),
    "audit_zendesk_organizations": (
        "zendesk_organization_doctor.py",
        "zendesk-organization-doctor/examples/sample.csv"),
    "audit_truck_hos": (
        "truck_hos_doctor.py",
        "truck-hos-doctor/examples/sample.csv"),
    "audit_woo_attributes": (
        "woo_attribute_doctor.py",
        "woo-attribute-doctor/examples/sample.csv"),
    "audit_woo_reviews": (
        "woo_review_doctor.py",
        "woo-review-doctor/examples/reviews.csv"),
    "audit_wp_roles": (
        "wp_role_doctor.py",
        "wp-role-doctor/examples/sample.csv"),
    'audit_amazon_settlement': (
        'amazon_settlement_doctor.py',
        'amazon-settlement-doctor/samples/sample.tsv'),
    'audit_asana_task': (
        'asana_task_doctor.py',
        'asana-task-doctor/examples/sample.csv'),
    'audit_broker_credit': (
        'broker_credit_doctor.py',
        'broker-credit-doctor/examples/invoices.csv'),
    'audit_broker_quickpay': (
        'broker_quickpay_doctor.py',
        'broker-quickpay-doctor/examples/sample.csv'),
    'audit_calendly_booking': (
        'calendly_booking_doctor.py',
        'calendly-booking-doctor/examples/sample.csv'),
    'audit_carrier_insurance': (
        'carrier_insurance_doctor.py',
        'carrier-insurance-doctor/examples/sample.csv'),
    'audit_carrier_onboarding': (
        'carrier_onboarding_doctor.py',
        'carrier-onboarding-doctor/examples/packets.csv'),
    'audit_clickup_task': (
        'clickup_task_doctor.py',
        'clickup-task-doctor/examples/sample.csv'),
    'audit_chat_transcript': (
        'chat_transcript_doctor.py',
        'chat-transcript-doctor/examples/chats.csv'),
    'audit_csv_data': (
        'csv_data_doctor.py',
        'csv-data-doctor/examples/messy.csv'),
    'audit_dispatch_schedule': (
        'dispatch_schedule_doctor.py',
        'dispatch-schedule-doctor/examples/schedule.csv'),
    'audit_driver_qualification': (
        'driver_qualification_doctor.py',
        'driver-qualification-doctor/examples/drivers.csv'),
    'audit_etsy_listing': (
        'etsy_listing_doctor.py',
        'etsy-listing-doctor/samples/sample.csv'),
    'audit_eventbrite_attendee': (
        'eventbrite_attendee_doctor.py',
        'eventbrite-attendee-doctor/examples/sample.csv'),
    'audit_freshdesk_ticket': (
        'freshdesk_ticket_doctor.py',
        'freshdesk-ticket-doctor/samples/sample.csv'),
    'audit_gorgias_ticket': (
        'gorgias_ticket_doctor.py',
        'gorgias-ticket-doctor/samples/sample.csv'),
    'audit_google_ads_spend': (
        'google_ads_spend_doctor.py',
        'google-ads-spend-doctor/samples/sample.csv'),
    'audit_hubspot_contact': (
        'hubspot_contact_doctor.py',
        'hubspot-contact-doctor/samples/sample.csv'),
    'audit_ifta_fuel': (
        'ifta_fuel_doctor.py',
        'ifta-fuel-doctor/samples/mileage.csv'),
    'audit_intercom_fin': (
        'intercom_fin_doctor.py',
        'intercom-fin-doctor/samples/sample.csv'),
    'audit_fuel_card': (
        'fuel_card_doctor.py',
        'fuel-card-doctor/examples/transactions.csv'),
    'audit_fuel_tax': (
        'fuel_tax_doctor.py',
        'fuel-tax-doctor/examples/fuel-tax.csv'),
    'audit_jira_issue': (
        'jira_issue_doctor.py',
        'jira-issue-doctor/samples/sample.csv'),
    'audit_klaviyo_list': (
        'klaviyo_list_doctor.py',
        'klaviyo-list-doctor/samples/sample.csv'),
    'audit_linear_issue': (
        'linear_issue_doctor.py',
        'linear-issue-doctor/examples/sample.csv'),
    'audit_livechat_rating': (
        'livechat_rating_doctor.py',
        'livechat-rating-doctor/examples/sample.csv'),
    'audit_load_board': (
        'load_board_doctor.py',
        'load-board-doctor/examples/sample.csv'),
    'audit_mailchimp_audience': (
        'mailchimp_audience_doctor.py',
        'mailchimp-audience-doctor/samples/sample.csv'),
    'audit_merchant_feed': (
        'merchant_feed_doctor.py',
        'merchant-feed-doctor/samples/sample.tsv'),
    'audit_paypal_transaction': (
        'paypal_transaction_doctor.py',
        'paypal-transaction-doctor/examples/sample.csv'),
    'audit_pipedrive_deal': (
        'pipedrive_deal_doctor.py',
        'pipedrive-deal-doctor/samples/sample.csv'),
    'audit_quickbooks_invoice': (
        'quickbooks_invoice_doctor.py',
        'quickbooks-invoice-doctor/samples/sample.csv'),
    'audit_salesforce_lead': (
        'salesforce_lead_doctor.py',
        'salesforce-lead-doctor/samples/sample.csv'),
    'audit_shopify_customer': (
        'shopify_customer_doctor.py',
        'shopify-customer-doctor/samples/sample.csv'),
    'audit_shopify_order': (
        'shopify_order_doctor.py',
        'shopify-order-doctor/samples/sample.csv'),
    'audit_shopify_product': (
        'shopify_product_doctor.py',
        'shopify-product-doctor/samples/sample.csv'),
    'audit_square_payment': (
        'square_payment_doctor.py',
        'square-payment-doctor/examples/sample.csv'),
    'audit_stripe_payout': (
        'stripe_payout_doctor.py',
        'stripe-payout-doctor/samples/sample.csv'),
    'audit_support_agent': (
        'support_agent_doctor.py',
        'support-agent-doctor/examples/tickets.csv'),
    'audit_support_csat': (
        'support_csat_doctor.py',
        'support-csat-doctor/examples/csat.csv'),
    'audit_support_escalation': (
        'support_escalation_doctor.py',
        'support-escalation-doctor/examples/tickets.csv'),
    'audit_support_handoff': (
        'support_handoff_doctor.py',
        'support-handoff-doctor/examples/handoffs.csv'),
    'audit_support_knowledge': (
        'support_knowledge_doctor.py',
        'support-knowledge-doctor/examples/articles.csv'),
    'audit_ticket_tag': (
        'ticket_tag_doctor.py',
        'ticket-tag-doctor/examples/tickets.csv'),
    'audit_toggl_timesheet': (
        'toggl_timesheet_doctor.py',
        'toggl-timesheet-doctor/examples/sample.csv'),
    'audit_trello_board': (
        'trello_board_doctor.py',
        'trello-board-doctor/examples/sample.csv'),
    'audit_truck_detention': (
        'truck_detention_doctor.py',
        'truck-detention-doctor/examples/detention.csv'),
    'audit_truck_inspection': (
        'truck_inspection_doctor.py',
        'truck-inspection-doctor/examples/inspections.csv'),
    'audit_truck_maintenance': (
        'truck_maintenance_doctor.py',
        'truck-maintenance-doctor/examples/maintenance.csv'),
    'audit_truck_toll': (
        'truck_toll_doctor.py',
        'truck-toll-doctor/examples/sample.csv'),
    'audit_typeform_response': (
        'typeform_response_doctor.py',
        'typeform-response-doctor/examples/sample.csv'),
    'audit_woo_abandoned_cart': (
        'woo_abandoned_cart_doctor.py',
        'woo-abandoned-cart-doctor/examples/carts.csv'),
    'audit_woo_coupon': (
        'woo_coupon_doctor.py',
        'woo-coupon-doctor/examples/coupons.csv'),
    'audit_woo_customer': (
        'woo_customer_doctor.py',
        'woo-customer-doctor/examples/customers.csv'),
    'audit_woo_inventory': (
        'woo_inventory_doctor.py',
        'woo-inventory-doctor/examples/inventory.csv'),
    'audit_woo_order': (
        'woo_order_doctor.py',
        'woo-order-doctor/examples/sample.csv'),
    'audit_woo_payment': (
        'woo_payment_doctor.py',
        'woo-payment-doctor/examples/payments.csv'),
    'audit_woo_product': (
        'woo_product_doctor.py',
        'woo-product-doctor/examples/sample.csv'),
    'audit_woo_refund': (
        'woo_refund_doctor.py',
        'woo-refund-doctor/examples/refunds.csv'),
    'audit_woo_shipping': (
        'woo_shipping_doctor.py',
        'woo-shipping-doctor/examples/zones.csv'),
    'audit_woo_subscription': (
        'woo_subscription_doctor.py',
        'woo-subscription-doctor/examples/subscriptions.csv'),
    'audit_woo_tax': (
        'woo_tax_doctor.py',
        'woo-tax-doctor/examples/taxes.csv'),
    'audit_woo_variation': (
        'woo_variation_doctor.py',
        'woo-variation-doctor/examples/variations.csv'),
    'audit_woo_webhook': (
        'woo_webhook_doctor.py',
        'woo-webhook-doctor/examples/sample.csv'),
    'audit_wp_autoload': (
        'wp_autoload_doctor.py',
        'wp-autoload-doctor/examples/options.csv'),
    'audit_wp_comment': (
        'wp_comment_doctor.py',
        'wp-comment-doctor/examples/comments.csv'),
    'audit_wp_database': (
        'wp_database_doctor.py',
        'wp-database-doctor/examples/sample.csv'),
    'audit_wp_form': (
        'wp_form_doctor.py',
        'wp-form-doctor/examples/submissions.csv'),
    'audit_wp_login': (
        'wp_login_doctor.py',
        'wp-login-doctor/examples/sample.csv'),
    'audit_wp_media': (
        'wp_media_doctor.py',
        'wp-media-doctor/examples/media.csv'),
    'audit_wp_multisite': (
        'wp_multisite_doctor.py',
        'wp-multisite-doctor/examples/multisite-users.csv'),
    'audit_wp_plugin_audit': (
        'wp_plugin_audit_doctor.py',
        'wp-plugin-audit-doctor/examples/plugins.csv'),
    'audit_wp_post': (
        'wp_post_doctor.py',
        'wp-post-doctor/examples/posts.csv'),
    'audit_wp_post_schedule': (
        'wp_post_schedule_doctor.py',
        'wp-post-schedule-doctor/examples/posts.csv'),
    'audit_wp_redirect': (
        'wp_redirect_doctor.py',
        'wp-redirect-doctor/examples/redirects.csv'),
    'audit_wp_revision': (
        'wp_revision_doctor.py',
        'wp-revision-doctor/examples/revisions.csv'),
    'audit_wp_seo': (
        'wp_seo_doctor.py',
        'wp-seo-doctor/examples/pages.csv'),
    'audit_wp_taxonomy': (
        'wp_taxonomy_doctor.py',
        'wp-taxonomy-doctor/examples/sample.csv'),
    'audit_wp_theme': (
        'wp_theme_doctor.py',
        'wp-theme-doctor/examples/themes.csv'),
    'audit_wp_user': (
        'wp_user_doctor.py',
        'wp-user-doctor/examples/users.csv'),
    'audit_xero_invoice': (
        'xero_invoice_doctor.py',
        'xero-invoice-doctor/samples/sample.csv'),
    'audit_zendesk_csat': (
        'zendesk_csat_doctor.py',
        'zendesk-csat-doctor/examples/sample.csv'),
    'audit_zendesk_field': (
        'zendesk_field_doctor.py',
        'zendesk-field-doctor/examples/sample.csv'),
    'audit_zendesk_group': (
        'zendesk_group_doctor.py',
        'zendesk-group-doctor/examples/sample.csv'),
    'audit_zendesk_macro': (
        'zendesk_macro_doctor.py',
        'zendesk-macro-doctor/examples/macros.csv'),
    'audit_zendesk_ticket': (
        'zendesk_ticket_doctor.py',
        'zendesk-ticket-doctor/examples/sample.csv'),
    'audit_zendesk_trigger': (
        'zendesk_trigger_doctor.py',
        'zendesk-trigger-doctor/examples/sample.csv'),
    'audit_zendesk_user': (
        'zendesk_user_doctor.py',
        'zendesk-user-doctor/examples/users.csv'),
    'audit_zendesk_view': (
        'zendesk_view_doctor.py',
        'zendesk-view-doctor/examples/sample.csv'),
}


def run_cli_direct(module, csv_path, extra_args=(), extra_files=None):
    """Run a vendored CLI directly and return its parsed JSON report."""
    command = [sys.executable, os.path.join(TOOLS_DIR, module),
               csv_path, "--json"] + list(extra_args)
    proc = subprocess.run(command, capture_output=True, text=True,
                          timeout=120)
    if proc.returncode != 0:
        raise AssertionError("direct CLI run failed: %s" % proc.stderr)
    return json.loads(proc.stdout)


class McpClient:
    """A minimal stdio MCP client for the tests."""

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, SERVER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.next_id = 0

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            self.proc.wait(timeout=30)
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except Exception:
                pass

    def send(self, payload):
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None):
        self.next_id += 1
        request_id = self.next_id
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise AssertionError(
                    "server closed stdout; stderr: %s"
                    % self.proc.stderr.read())
            response = json.loads(line)
            if response.get("id") == request_id:
                return response

    def notify(self, method, params=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def call_tool(self, name, arguments):
        return self.request("tools/call",
                            {"name": name, "arguments": arguments})


class DoctorMcpTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = McpClient()
        cls.init_response = cls.client.request("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "doctor-mcp-tests", "version": "0"},
        })
        cls.client.notify("notifications/initialized")

    @classmethod
    def tearDownClass(cls):
        cls.client.close()

    # -- handshake ------------------------------------------------------

    def test_initialize_handshake(self):
        result = self.init_response["result"]
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["serverInfo"],
                         {"name": "doctor-mcp", "version": "1.9.0"})
        self.assertIn("tools", result["capabilities"])

    def test_initialize_echoes_older_supported_version(self):
        client = McpClient()
        try:
            response = client.request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            })
            self.assertEqual(response["result"]["protocolVersion"],
                             "2024-11-05")
        finally:
            client.close()

    def test_initialize_unknown_version_falls_back(self):
        client = McpClient()
        try:
            response = client.request("initialize", {
                "protocolVersion": "1999-01-01",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            })
            self.assertEqual(response["result"]["protocolVersion"],
                             "2025-03-26")
        finally:
            client.close()

    def test_ping(self):
        response = self.client.request("ping")
        self.assertEqual(response["result"], {})

    def test_unknown_method(self):
        response = self.client.request("no/such-method")
        self.assertEqual(response["error"]["code"], -32601)

    # -- tools/list -----------------------------------------------------

    def test_tools_list(self):
        response = self.client.request("tools/list")
        tools = response["result"]["tools"]
        self.assertEqual([t["name"] for t in tools],
                         list(TOOL_SAMPLES.keys()))
        self.assertEqual(len(tools), 97)
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            expected_required = (["csv", "fuel_csv"]
                                 if tool["name"] == "audit_ifta_fuel"
                                 else ["csv"])
            self.assertEqual(schema["required"], expected_required)
            self.assertIn("csv", schema["properties"])
            self.assertEqual(schema["properties"]["csv"]["type"], "string")
            self.assertTrue(tool["description"])

    # -- tools/call: every tool against its sample ----------------------

    def test_every_tool_matches_direct_cli(self):
        for name, (module, sample_rel) in TOOL_SAMPLES.items():
            sample_path = os.path.join(REPOS, sample_rel)
            with open(sample_path, encoding="utf-8") as handle:
                csv_text = handle.read()
            with self.subTest(tool=name):
                arguments = {"csv": csv_text}
                if name == "audit_ifta_fuel":
                    fuel_path = os.path.join(
                        REPOS, "ifta-fuel-doctor/samples/fuel.csv")
                    with open(fuel_path, encoding="utf-8") as handle:
                        arguments["fuel_csv"] = handle.read()
                response = self.client.call_tool(name, arguments)
                result = response["result"]
                self.assertFalse(result["isError"], result)
                # These CLIs exit 1 on errors by default, so run
                # them the way the server does, with the exit-code
                # gate turned off.
                extra = (("--fail-on", "never")
                         if name in ("audit_merchant_feed",
                                     "audit_shopify_product",
                                     "audit_shopify_order",
                                     "audit_etsy_listing",
                                     "audit_shopify_customer",
                                     "audit_freshdesk_ticket",
                                     "audit_ifta_fuel",
                                     "audit_stripe_payout",
                                     "audit_google_ads_spend",
                                     "audit_klaviyo_list",
                                     "audit_amazon_settlement",
                                     "audit_gorgias_ticket",
                                     "audit_hubspot_contact",
                                     "audit_intercom_fin",
                                     "audit_jira_issue",
                                     "audit_mailchimp_audience",
                                     "audit_pipedrive_deal",
                                     "audit_quickbooks_invoice",
                                     "audit_salesforce_lead",
                                     "audit_xero_invoice",
                                     "audit_asana_task",
                                     "audit_calendly_booking",
                                     "audit_eventbrite_attendee",
                                     "audit_paypal_transaction",
                                     "audit_square_payment",
                                     "audit_toggl_timesheet",
                                     "audit_clickup_task",
                                     "audit_linear_issue",
                                     "audit_trello_board",
                                     "audit_typeform_response") else ())
                if name == "audit_ifta_fuel":
                    extra = extra + (os.path.join(
                        REPOS, "ifta-fuel-doctor/samples/fuel.csv"),)
                expected = run_cli_direct(module, sample_path,
                                          extra_args=extra)
                actual = result["structuredContent"]
                if name == "audit_csv_data":
                    # csv-data-doctor embeds the input path in its
                    # report, and the server runs on a temporary file,
                    # so compare everything except that one field.
                    actual = dict(actual)
                    actual.pop("file", None)
                    expected = dict(expected)
                    expected.pop("file", None)
                if name in ("audit_shopify_product",
                            "audit_wp_taxonomy",
                            "audit_zendesk_csat"):
                    # These CLIs embed the input path in the report's
                    # file field, the same case as csv-data-doctor.
                    actual = dict(actual)
                    actual.pop("file", None)
                    expected = dict(expected)
                    expected.pop("file", None)
                if name == "audit_merchant_feed":
                    # merchant-feed-doctor embeds the input path in
                    # summary.file, the same case nested one level.
                    actual = dict(actual)
                    actual["summary"] = dict(actual["summary"])
                    actual["summary"].pop("file", None)
                    expected = dict(expected)
                    expected["summary"] = dict(expected["summary"])
                    expected["summary"].pop("file", None)
                if name in ("audit_freshdesk_ticket",
                            "audit_amazon_settlement",
                            "audit_gorgias_ticket",
                            "audit_jira_issue",
                            "audit_pipedrive_deal",
                            "audit_calendly_booking",
                            "audit_clickup_task",
                            "audit_linear_issue",
                            "audit_trello_board",
                            "audit_typeform_response"):
                    # These CLIs stamp their report with the current
                    # time in as_of, which differs between the server
                    # run and the direct run, so compare everything
                    # except that one field.
                    actual = dict(actual)
                    actual.pop("as_of", None)
                    expected = dict(expected)
                    expected.pop("as_of", None)
                if name == "audit_woo_webhook":
                    # woo-webhook-doctor embeds the input path in its
                    # report's source field, the same case as above.
                    actual = dict(actual)
                    actual.pop("source", None)
                    expected = dict(expected)
                    expected.pop("source", None)
                self.assertEqual(actual, expected)
                self.assertEqual(
                    json.loads(result["content"][0]["text"]),
                    result["structuredContent"])

    def test_zendesk_organizations_with_users_csv(self):
        module, sample_rel = TOOL_SAMPLES["audit_zendesk_organizations"]
        sample_path = os.path.join(REPOS, sample_rel)
        users_path = os.path.join(
            REPOS, "zendesk-organization-doctor/examples/users.csv")
        with open(sample_path, encoding="utf-8") as handle:
            csv_text = handle.read()
        with open(users_path, encoding="utf-8") as handle:
            users_text = handle.read()
        response = self.client.call_tool(
            "audit_zendesk_organizations",
            {"csv": csv_text, "users_csv": users_text})
        result = response["result"]
        self.assertFalse(result["isError"], result)
        expected = run_cli_direct(
            module, sample_path,
            extra_args=("--users-file", users_path))
        self.assertEqual(result["structuredContent"], expected)

    # -- tools/call: options --------------------------------------------

    def test_option_group_filter(self):
        module, sample_rel = TOOL_SAMPLES["audit_zendesk_sla"]
        sample_path = os.path.join(REPOS, sample_rel)
        with open(sample_path, encoding="utf-8") as handle:
            csv_text = handle.read()
        # Pick a group that appears in the sample from the direct report.
        report = run_cli_direct(module, sample_path)
        group = report["breach_rate_by_group"][0]["name"]
        response = self.client.call_tool(
            "audit_zendesk_sla", {"csv": csv_text, "group": group})
        result = response["result"]
        self.assertFalse(result["isError"], result)
        expected = run_cli_direct(module, sample_path,
                                  extra_args=("--group", group))
        self.assertEqual(result["structuredContent"], expected)

    def test_option_max_admins(self):
        module, sample_rel = TOOL_SAMPLES["audit_wp_roles"]
        sample_path = os.path.join(REPOS, sample_rel)
        with open(sample_path, encoding="utf-8") as handle:
            csv_text = handle.read()
        response = self.client.call_tool(
            "audit_wp_roles", {"csv": csv_text, "max_admins": 3})
        result = response["result"]
        self.assertFalse(result["isError"], result)
        expected = run_cli_direct(module, sample_path,
                                  extra_args=("--max-admins", "3"))
        self.assertEqual(result["structuredContent"], expected)

    def test_option_cycle_choice(self):
        module, sample_rel = TOOL_SAMPLES["audit_truck_hos"]
        sample_path = os.path.join(REPOS, sample_rel)
        with open(sample_path, encoding="utf-8") as handle:
            csv_text = handle.read()
        response = self.client.call_tool(
            "audit_truck_hos", {"csv": csv_text, "cycle": 60})
        result = response["result"]
        self.assertFalse(result["isError"], result)
        expected = run_cli_direct(module, sample_path,
                                  extra_args=("--cycle", "60"))
        self.assertEqual(result["structuredContent"], expected)

    # -- tools/call: failures -------------------------------------------

    def test_malformed_csv_returns_tool_error(self):
        response = self.client.call_tool(
            "audit_zendesk_sla", {"csv": "garbage,header\n1,2\n"})
        result = response["result"]
        self.assertTrue(result["isError"])
        self.assertIn("ticket_id", result["content"][0]["text"])

    def test_unknown_tool_is_invalid_params(self):
        response = self.client.call_tool("audit_nothing", {"csv": "a,b\n"})
        self.assertEqual(response["error"]["code"], -32602)

    def test_missing_csv_is_invalid_params(self):
        response = self.client.call_tool("audit_wp_roles", {})
        self.assertEqual(response["error"]["code"], -32602)

    def test_wrong_type_is_invalid_params(self):
        response = self.client.call_tool(
            "audit_wp_roles", {"csv": "a,b\n", "max_admins": "three"})
        self.assertEqual(response["error"]["code"], -32602)

    def test_unknown_property_is_invalid_params(self):
        response = self.client.call_tool(
            "audit_wp_roles", {"csv": "a,b\n", "bogus": 1})
        self.assertEqual(response["error"]["code"], -32602)

    def test_bad_enum_is_invalid_params(self):
        response = self.client.call_tool(
            "audit_truck_hos", {"csv": "a,b\n", "cycle": 55})
        self.assertEqual(response["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
