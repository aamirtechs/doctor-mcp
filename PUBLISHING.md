# Publishing doctor-mcp

Version 1.7.0 approved by Amir on 2026-12-20 for GitHub, PyPI,
and the MCP Registry.

## What is ready

- `pyproject.toml` builds a wheel and sdist with setuptools. The wheel
  installs a `doctor-mcp` console command and bundles all 87 vendored
  engines under `doctor_mcp/tools/`.
- `README.md` carries the ownership line
  `mcp-name: io.github.aamirtechs/doctor-mcp` for the official MCP
  Registry.
- `server.json` describes the PyPI package for the official MCP
  Registry, name `io.github.aamirtechs/doctor-mcp`, version 1.7.0,
  stdio transport.
- Local proof for 1.7.0 (2026-12-20): full test suite passes
  (17 tests, all 87 tools compared against their vendored CLIs on
  sample files), wheel and sdist built in `dist/`, and a fresh-venv
  install of the wheel handshakes as doctor-mcp 1.7.0 with exactly
  87 tools, with all ten new tools callable on their samples.

## Amir steps, in order

1. Approve publishing 1.7.0.
2. Upload the prepared files, for example with twine:
   `twine upload dist/doctor_mcp-1.7.0-py3-none-any.whl dist/doctor-mcp-1.7.0.tar.gz`
   Muse can run this once the token is available through a secure
   route, or Amir can run it locally. Never paste the token in chat.
3. Verify the PyPI page shows version 1.7.0 and the README with the
   `mcp-name:` line.
4. Publish `server.json` to the MCP Registry:
   `mcp-publisher login github`, then `mcp-publisher publish`.
   Registry versions are immutable, so publish only after the PyPI
   upload is confirmed live.
5. Then update the Glama, mcp.so, and Smithery listings. The Smithery
   bundle is rebuilt for 1.7.0; see SMITHERY.md.

## Before any re-upload

Bump the version in `pyproject.toml`, `server.json`, and
`SERVER_VERSION` in `doctor_mcp.py` together, rebuild `dist/`, and
repeat the fresh-venv handshake check.
