# Repository Guidelines

## Project Overview

qmt-rpyc is an RPyC bridge that exposes stable typed business operations backed by full QMT (BigQMT) to remote clients. The server runs on Windows beside full QMT; the client package works on Linux, macOS, and Windows.

## Project Structure

- `src/qmt_rpyc/contracts/`: pure Python requests and results grouped by business capability; operation registry and schema generation.
- `src/qmt_rpyc/client/`: explicit `QmtClient` and typed capability groups, download handles and read-only diagnostics.
- `src/qmt_rpyc/transport/`: socket authentication, RPyC connection, JSON codec and correlated messages.
- `src/qmt_rpyc/server/`: RPC entry, operation dispatch, downloads, health and process lifecycle.
- `src/qmt_rpyc/adapters/`: typed provider interfaces and adapter registry; `bigqmt/` owns the Windows named-pipe bridge, strategy generator, translation and connection lifecycle.
- `src/qmt_rpyc/storage/`: query-driven SQLite persistent cache, coverage evidence and local adjustment derivation.
- `tests/`: portable tests with a synthetic BigQMT bridge; opt-in live tests.
- `scripts/`: setup, verification, strategy build, schema export and read-only benchmarking.

## Setup, Run, and Test Commands

Client / portable development setup:

```bash
scripts/setup.sh
source .venv/bin/activate
pip install -e ".[server,dev]"
```

Windows server setup and startup:

```bat
scripts\setup.bat
.venv\Scripts\qmt-rpyc-server.exe --config .env start
```

Common test commands:

```bash
python -m pytest tests/ -v -m "not live"
python -m pytest tests/test_service.py -v
python -m pytest tests/test_live_integration.py -v
bash scripts/test.sh
```

`scripts/test.sh` runs the portable client-oriented subset. Live tests are opt-in via `QMT_RPYC_LIVE=1` and use the client profile named by `QMT_RPYC_PROFILE` (default: `default`). They can run from Linux/macOS without a local QMT installation; connection failures fail once enabled.

Important helpers:

| Path | Purpose |
|---|---|
| `qmt-rpyc-server init / check / qmt generate` | Initializes configuration, checks the local BigQMT pipe environment, and generates the GBK Python 3.6 bridge strategy without requiring RPC. |
| `scripts/build_bigqmt_strategy.py` | Generates the standalone BigQMT bridge strategy for release bundles. |
| `scripts/setup.bat` | Creates the Windows server environment, installs dependencies, and runs the environment check. |
| `scripts/setup.sh` | Creates a cross-platform virtual environment. |

## Architecture and Data Flow

`qmt-rpyc-server start` runs in the background by default; use `--foreground` for console debugging. Each Python environment manages one local process through `stop`, `restart`, and `status`. Both CLI `update` commands upgrade locally, reject editable installs, drain a running service, and leave it stopped while printing next steps.

`server/main.py` composes typed providers, persistent cache decoration, task manager, dispatcher and authenticated RPyC service. RPC starts independently of background bridge connection attempts. `service.py` exposes contract negotiation and JSON operation calls, plus a separately gated diagnostic RPC.

`contracts/operations.py` fixes the 24 public operations. Public requests/results are frozen dataclasses grouped by domain; protocol versions belong to metadata, not import paths. Contracts never depend on transport, client, server or adapters. The client never imports server or adapters. `__init__.py` contains exports only.

Adapters return public models directly; native names and transformations remain inside the selected adapter (`bigqmt`, selectable via `QMT_RPYC_ADAPTER`). BigQMT strategy artifacts must use GBK and Python 3.6-compatible source (`ast.parse(..., feature_version=(3, 6))`); the external service runs on Python 3.9+. The explicitly enabled `QMT_RPYC_DEBUG=1` diagnostic entry may invoke allowlisted read-only strategy/bridge diagnostics outside the operation registry; it is authenticated, off by default, and not a stable application contract. `adapters/interfaces.py` is the replacement seam, not generic string invocation.

Keep bounded concurrent batch execution (500 distinct codes maximum, per-item errors, input order). Non-idempotent requests never retry after an unknown outcome. Public callback/event delivery is outside the contract. See `docs/design/architecture.md` and `docs/api/contract.md`.

Keep design decisions, their tradeoffs and current mechanisms together in one
document per topic under `docs/design/`; do not maintain separate ADR files.
README provides usage entry points, API docs describe caller-visible behavior,
`CONTEXT.md` defines terms, and `CHANGELOG.md` retains release history. Link to
authoritative definitions instead of repeating mutable versions or schemas.

## Runtime Constraints and Configuration

- Both client and server support Python 3.9+ (64-bit Python 3.9+ on Windows for the server).
- The BigQMT strategy file runs inside full QMT's embedded Python 3.6 runtime and must remain GBK-encoded.
- Runtime API exposure is fixed by `src/qmt_rpyc/contracts/operations.py`; shipped contracts are immutable.
- Diagnostic discovery does not guarantee JSON transport compatibility. Native callbacks cannot be passed through the debug JSON interface.
- Production deployment is confined to a trusted internal LAN. It authenticates clients with the shared `QMT_RPYC_AUTH_KEY`; TLS and mTLS are optional via `QMT_RPYC_TLS_*` variables and perform per-connection handshakes in worker threads.
- Each server instance is dedicated to one person's QMT deployment and securities account environment. Possession of `QMT_RPYC_AUTH_KEY` grants full trust within that server instance; per-client authorization and multi-tenant isolation are out of scope.
- Source setup/start scripts explicitly use the repository `.env`; the managed Windows installation defaults to `%LOCALAPPDATA%\qmt-rpyc\config.env`. Use `qmt-rpyc-server --config PATH init` for other locations. Server environment variables override the selected config. Never commit authentication keys, account IDs, certificates, local QMT paths, or logs.
- Authentication uses an HMAC-SHA256 server challenge before RPyC startup, with per-IP failure throttling.

## Coding Style and Naming

Use four-space indentation. Follow existing Python naming: `snake_case` for functions and variables, `PascalCase` for classes, and `UPPER_SNAKE_CASE` for constants. Prefer focused modules, small functions, early returns, immutable updates, explicit boundary validation, named constants, and detailed server-side error logging. Do not silently swallow errors.

No formatter or linter is configured, so match neighboring code and keep imports orderly. Preserve CRLF endings in `.bat` and `.cmd` files as required by `.gitattributes`.

## Testing Guidelines

Name files `test_<area>.py` and tests `test_<behavior>`. Add focused regression coverage for bug fixes and use the synthetic BigQMT bridge fixtures in `tests/fixtures.py` unless real QMT behavior is specifically under test. `tests/conftest.py` adds the repository root and `src` to `sys.path`. All non-live tests run on Python 3.9+ with `.[server,dev]` without external native SDKs. No coverage threshold is currently enforced.

`QmtClient.self_test()` probes read-only typed capabilities; unavailable capabilities or missing account inputs skip. Live tests require an explicit `QMT_RPYC_LIVE=1` and a configured client profile.

## Commit and Pull Request Guidelines

Use concise Conventional Commit subjects matching recent history: `feat:`, `fix:`, `perf:`, `refactor:`, `docs:`, or `chore:`. Keep each commit scoped to one logical change. Pull requests should explain motivation and behavior changes, list commands run, link relevant issues or design documents, and identify Windows/QMT-specific validation. Include logs or screenshots only when they clarify runtime behavior.

## Release Process

Versions are defined in `src/qmt_rpyc/version.py` and tags use the matching
`v<version>` form, for example `0.9.2` and `v0.9.2`. Python package
versions and release tags are immutable: never reuse a published version or
move an existing release tag.

Before creating a release:

1. Start from an up-to-date `master` branch with no unrelated worktree
   changes.
2. Review the complete diff and scan tracked files and the built wheel/sdist
   for authentication keys, account IDs, certificates, local QMT paths, logs,
   and other local environment data.
3. Update `src/qmt_rpyc/version.py`, `CHANGELOG.md`, the online installer
   release pin `QMT_RPYC_VERSION` in `install-server.bat`, and version-specific
   examples in `README.md` and `README.en.md`.
4. Run `python -m pytest tests/ -v -m "not live"`. Live tests skip unless explicitly enabled,
   but the portable and mocked suites must pass.
5. Build into a clean temporary directory with `python -m build --outdir
   <temp-dir>`, run `python -m twine check <temp-dir>/*`, install the wheel in
   a fresh virtual environment, and smoke-test both `qmt-rpyc-client` and
   `qmt-rpyc-server` help/version commands.
6. Commit the release preparation with a scoped Conventional Commit, create
   the matching annotated tag, then push the commit and tag.
