# Changelog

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
