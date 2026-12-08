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
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools")

# ---------------------------------------------------------------------------
# Tool definitions.
#
# Each entry maps a tool name to its vendored module and its options. An
# option entry is (property name, CLI flag, kind, schema fragment), where
# kind is "value" (pass flag plus value) or "users_file" (the value is CSV
# text written to a second temporary file whose path is passed).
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
                "required": ["csv"],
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
    elif kind == "string":
        if not isinstance(value, str):
            raise InvalidParams(
                "%s: property %r must be a string" % (tool_name, prop_name))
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
        for prop_name, flag, kind, _schema in tool["options"]:
            if prop_name not in arguments:
                continue
            value = arguments[prop_name]
            if kind == "users_file":
                with tempfile.NamedTemporaryFile(
                        "w", suffix=".csv", prefix="doctor-mcp-users-",
                        delete=False, encoding="utf-8",
                        newline="") as handle:
                    handle.write(value)
                    users_path = handle.name
                tmp_paths.append(users_path)
                command += [flag, users_path]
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
