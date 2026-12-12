# qmt-rpyc

A typed Python bridge to full QMT (BigQMT). The Windows server connects to full QMT via a generated GBK Python 3.6 strategy over a local Windows named pipe; the client runs on Linux, macOS, and Windows.

Current version: **0.10.7** (matching client, server, and strategy builds are recommended).
[中文](README.md) · [Architecture](docs/design/architecture.md) · [API Contract](docs/api/contract.md) · [Versioning](docs/versioning.md) · [Persistent Cache](docs/design/persistent-cache.md) · [Local Updates](docs/design/software-update.md) · [Security](SECURITY.md)

## Installation and configuration

Both client and Windows server require Python 3.9+ (64-bit Python 3.9+ on Windows for the server), with no external `xtquant`, `numpy`, `pandas`, or `psutil` dependencies.

### Client

```bash
python -m pip install "qmt-rpyc==0.10.7"
qmt-rpyc-client init --profile office --host <server-ip>
export QMT_RPYC_AUTH_KEY='<server-auth-key>'
qmt-rpyc-client check --profile office
```

Profiles store non-secret connection settings by default and read `QMT_RPYC_AUTH_KEY` from the environment (pass `--store-plaintext` to `init` to save credentials in `0600` `client.toml`). When `QMT_RPYC_HOST` and `QMT_RPYC_AUTH_KEY` are set, the default profile works without a config file. Precedence: CLI flags > environment variables > profile > defaults.

### Windows server

Extract the Windows ZIP with the managed installer. For a **new installation**, run `install-server.bat`. The installer prefers the bundled wheel, otherwise it downloads the pinned release. It preserves existing configuration.

For an **existing installation**, migrate once from PowerShell in the extracted directory. Use the first command for a pip installation on PATH, or the second for the old managed venv.

```powershell
.\install-server.bat --migrate (Get-Command qmt-rpyc-server).Source
# OR
.\install-server.bat --migrate
```

Alternatively, install from PyPI or a source checkout:

```bat
REM Install from PyPI
py -3 -m pip install "qmt-rpyc[server]==0.10.7"

REM Editable source setup (creates .venv and uses repository .env)
scripts\setup.bat
.venv\Scripts\qmt-rpyc-server.exe --config .env start
```

Use the stable launcher after installation or migration. The alias applies to the current PowerShell session. For future sessions put `%LOCALAPPDATA%\qmt-rpyc\bin` before the original Python Scripts directory on PATH. The installer leaves PATH unchanged.

```powershell
Set-Alias qmt-rpyc-server "$env:LOCALAPPDATA\qmt-rpyc\bin\qmt-rpyc-server.cmd"
qmt-rpyc-server --version
qmt-rpyc-server start
qmt-rpyc-server status
qmt-rpyc-server stop
qmt-rpyc-server restart
```

The managed server config defaults to `%LOCALAPPDATA%\qmt-rpyc\config.env` (override with `--config PATH`; environment variables override file values; see `.env.example`).

## Full QMT strategy deployment

The Windows Release ZIP bundles a GBK `bigqmt_strategy.py` using the default pipe name. To use a custom pipe or regenerate after an upgrade (no source checkout or running QMT required):

```powershell
$serverExe = "$env:LOCALAPPDATA\qmt-rpyc\bin\qmt-rpyc-server.cmd"
& $serverExe qmt generate --output .\bigqmt_strategy.py --force
```

Copy the file into full QMT preserving **GBK encoding** and run it as a standalone strategy (stop the previous bridge strategy first to avoid pipe conflicts), then run server `check`/`start` and client `check`/`self-test`.

## Local upgrades

```powershell
qmt-rpyc-server update
qmt-rpyc-server update --pre
qmt-rpyc-server update --version 0.10.7
qmt-rpyc-server rollback
```

The managed launcher installs and verifies the candidate while the old service is available. It then drains, stops and switches versions. The terminal reports the final result. `unchanged` preserves the service state. After `updated` or `rolled_back`, check the matching BigQMT strategy and run `check` and `start`. Rollback selects the previous local environment and keeps configuration and cache data. If another command holds `command.lock`, wait for it to finish. Keep the lock file in place.

The default channel is PyPI stable. `--pre` uses TestPyPI and `--version` allows exact downgrades. For a MINOR version change, coordinate client, server and strategy. To repair only the manager from a new ZIP, close other management commands and run `install-server.bat --repair-manager`.

Ordinary installations update in place. On Windows run `python -m qmt_rpyc.cli.client update` or `python -m qmt_rpyc.cli.server update` with the intended interpreter. Linux and macOS also support `qmt-rpyc-client update`. Use Git for editable installations. See [local update design](docs/design/software-update.md) and [versioning](docs/versioning.md).

## Python and CLI usage

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile("office") as client:
    ticks = client.market.get_ticks(["510050.SH"]).require_all()
    print(ticks["510050.SH"].last_price)
    print(client.options.get_expiry_dates("510050.SH"))
    print(client.system.get_health())
```

Public models live in `qmt_rpyc.contracts.<domain>` and errors in `qmt_rpyc.contracts.errors`. Batch calls accept up to 500 distinct codes, preserving input order and per-item failures (`require_all()` raises on any item failure).

```bash
qmt-rpyc-client api list
qmt-rpyc-client api describe market.get_ticks
qmt-rpyc-client call --profile office market.get_ticks --payload '{"codes":["510050.SH"]}'
qmt-rpyc-client self-test --profile office
```

- Every command supports `--help` for options and examples; `api` inspects the local contract offline (add `--json` for machine-readable output).
- Trading CLI calls require `--confirm-trading`. Order submission does not assert a fill, and cancellation does not assert final broker cancellation.
- With `QMT_RPYC_DEBUG=1` on the server, use `qmt-rpyc-client debug` or `DebugClient` for allowlisted read-only diagnostics. See [debug interface](docs/api/debug.md).

## Cache, reliability, and security

- **Persistent cache**: The server stores business tables in `%LOCALAPPDATA%\qmt-rpyc\data.sqlite3` (override via `QMT_RPYC_CACHE_PATH`). Eight read operations accept `refresh=True` for synchronous source refresh. See [persistent cache](docs/design/persistent-cache.md).
- **Reliability**: RPC starts independently of the background QMT bridge connection and recovers automatically. Mutations are never retried after an unknown outcome. BigQMT history, financial, and index-weight downloads are compatibility no-ops. See [architecture](docs/design/architecture.md).
- **Security**: Sockets authenticate via HMAC-SHA256 before RPyC starts, with strict JSON payloads and pickle disabled. HMAC does not encrypt traffic—deploy on a trusted internal LAN, or enable TLS/mTLS or a VPN over untrusted networks. See [SECURITY.md](SECURITY.md).

## Development and testing

```bash
scripts/setup.sh && source .venv/bin/activate
python -m pip install -e ".[server,dev]"
python -m pytest tests/ -v -m "not live"
bash scripts/test.sh
```

Non-live tests use a synthetic BigQMT bridge and run portably on Python 3.9+. Opt-in read-only live tests require a configured profile and `QMT_RPYC_LIVE=1` with `tests/test_live_integration.py`.

This project does not distribute QMT and does not provide investment advice. [MIT License](LICENSE).
