# Publishing doctor-mcp

Version 1.8.0 approved by Amir on 2026-12-23 for GitHub, PyPI,
and the MCP Registry.

## What is ready

- `pyproject.toml` builds a wheel and sdist with setuptools. The wheel
  installs a `doctor-mcp` console command and bundles all 93 vendored
  engines under `doctor_mcp/tools/`.
- `README.md` carries the ownership line
  `mcp-name: io.github.aamirtechs/doctor-mcp` for the official MCP
  Registry.
- `server.json` describes the PyPI package for the official MCP
  Registry, name `io.github.aamirtechs/doctor-mcp`, version 1.8.0,
  stdio transport.
- Local proof for 1.8.0 (2026-12-23): full test suite passes
  (17 tests, all 93 tools compared against their vendored CLIs on
  sample files), wheel and sdist built in `dist/`, and a fresh-venv
  install of the wheel handshakes as doctor-mcp 1.8.0 with exactly
  93 tools, with all six new tools callable on their samples.

## Publish steps, in order

1. Push the 1.8.0 snapshot to GitHub main and verify the live head.
2. Trigger the PyPI Trusted Publishing workflow
   (`.github/workflows/publish.yml`, workflow_dispatch only) in the
   signed-in browser, then verify the PyPI page shows version 1.8.0
   and the README with the `mcp-name:` line.
3. Publish `server.json` to the MCP Registry immediately after a
   fresh login, because the registry token expires quickly:
   `mcp-publisher login github`, authorize the device code in the
   signed-in browser, then `mcp-publisher publish`. Registry
   versions are immutable, so publish only after the PyPI upload is
   confirmed live.
4. Then update the Glama listing if it still shows an older version.

## Before any re-upload

Bump the version in `pyproject.toml`, `server.json`, and
`SERVER_VERSION` in `doctor_mcp.py` together, rebuild `dist/`, and
repeat the fresh-venv handshake check.
