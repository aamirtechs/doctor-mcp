# doctor-mcp

An MCP (Model Context Protocol) server that exposes eight data audit
tools to AI agents: carrier safety, support queues, Zendesk SLAs and
organizations, truck hours of service, WooCommerce attributes and
reviews, and WordPress roles. Each tool takes the contents of a CSV
export, runs a proven audit engine on it, and returns a structured JSON
report of everything wrong with the data.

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

Every tool has one required input, `csv`: the full contents of the CSV
export as a string. Each tool also accepts optional tuning properties
that mirror the underlying CLI's flags (thresholds, date cutoffs, and
filters), documented in the tool's input schema. The report comes back
both as pretty-printed JSON text and as `structuredContent`.

## Install

There is nothing to install beyond Python itself.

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

Restart the client after saving. The eight `audit_*` tools should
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

- `--out` (all eight CLIs): writes the report to a file. The report is
  already the tool result, so there is nothing for it to do here.
- `--json` (all eight): always on. The server needs the JSON report.
- `--check` and `--strict` (all eight): exist to make the CLI exit
  nonzero when findings exist. A successful audit is a successful tool
  call here, so they are never passed.
- `--version` (zendesk-sla-doctor): prints the CLI version and exits;
  not an audit option.
- `--breached-out` (zendesk-sla-doctor) and `--verdicts-out`
  (carrier-safety-doctor): write a subset of rows to a CSV file, the
  same file-writing case as `--out`.

Every other CLI option is mapped to a tool property with the same
semantics and the same default.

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
