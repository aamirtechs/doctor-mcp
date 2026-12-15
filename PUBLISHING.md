# Publishing doctor-mcp

Version 1.6.0 is prepared locally only. Nothing in this version has been published yet; 1.5.0 is live on PyPI and the MCP Registry.

## What is ready

- `pyproject.toml` builds a wheel and sdist with setuptools. The wheel
  installs a `doctor-mcp` console command and bundles all 77 vendored
  engines under `doctor_mcp/tools/`.
- `README.md` carries the ownership line
  `mcp-name: io.github.aamirtechs/doctor-mcp` for the official MCP
  Registry.
- `server.json` describes the PyPI package for the official MCP
  Registry, name `io.github.aamirtechs/doctor-mcp`, version 1.6.0,
  stdio transport.
- Local proof for 1.6.0 is recorded in the release notes for this
  version; 1.5.0 is live on PyPI and the MCP Registry, and 1.6.0 is
  prepared locally only until Amir approves publishing.

## Amir steps, in order

1. Create a PyPI account and enable two-factor authentication.
2. Create a PyPI API token. Never paste it in chat.
3. Upload the prepared files, for example with twine:
   `twine upload dist/doctor_mcp-1.6.0-py3-none-any.whl dist/doctor_mcp-1.6.0.tar.gz`
   Muse can run this once the token is available through a secure
   route, or Amir can run it locally.
4. Verify the PyPI page shows version 1.6.0 and the README with the
   `mcp-name:` line.
5. Install the MCP Registry publisher, authenticate with GitHub,
   validate and publish `server.json`:
   `mcp-publisher login github`, then `mcp-publisher publish`.
   Registry versions are immutable, so publish only after the PyPI
   upload is confirmed live.
6. Then list on Glama, mcp.so, and Smithery, and open the
   awesome-mcp-servers PR with the Glama badge.

## Before any re-upload

Bump the version in `pyproject.toml`, `server.json`, and
`SERVER_VERSION` in `doctor_mcp.py` together, rebuild `dist/`, and
repeat the fresh-venv handshake check.
