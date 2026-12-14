# Publishing doctor-mcp

Prepared locally. Nothing here has been published yet.

## What is ready

- `pyproject.toml` builds a wheel and sdist with setuptools. The wheel
  installs a `doctor-mcp` console command and bundles all 73 vendored
  engines under `doctor_mcp/tools/`.
- `README.md` carries the ownership line
  `mcp-name: io.github.aamirtechs/doctor-mcp` for the official MCP
  Registry.
- `server.json` describes the PyPI package for the official MCP
  Registry, name `io.github.aamirtechs/doctor-mcp`, version 1.4.0,
  stdio transport.
- Local proof, 2026-12-14: wheel and sdist built in `dist/`, wheel
  installed into a fresh venv, `doctor-mcp` answered MCP initialize
  as version 1.4.0 and `tools/list` returned exactly 73 tools.
- The PyPI name `doctor-mcp` returned 404 from the PyPI JSON API on
  2026-12-14, so it appears unclaimed. Claim it by publishing; a
  name is not reserved until the first upload lands.

## Amir steps, in order

1. Create a PyPI account and enable two-factor authentication.
2. Create a PyPI API token. Never paste it in chat.
3. Upload the prepared files, for example with twine:
   `twine upload dist/doctor_mcp-1.4.0-py3-none-any.whl dist/doctor-mcp-1.4.0.tar.gz`
   Muse can run this once the token is available through a secure
   route, or Amir can run it locally.
4. Verify the PyPI page shows version 1.4.0 and the README with the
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
