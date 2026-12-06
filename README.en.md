# qmt-rpyc

A typed Python bridge to full QMT (BigQMT). The Windows server connects to full QMT through a generated GBK Python 3.6 strategy over a local Windows named pipe; both client and server run on Python 3.9+ without external `xtquant`, `numpy`, `pandas`, or `psutil` dependencies.

Current source version: **0.10.1**. Matching builds are recommended; connection compatibility is checked by contract version and hash. [中文](README.md) · [Architecture](docs/design/architecture.md) · [Operations and fields](docs/api/contract.md)

## Installation and startup

```bash
scripts/setup.sh
source .venv/bin/activate
qmt-rpyc-client init --profile office
qmt-rpyc-client check --profile office
```

Install the client with `python -m pip install "qmt-rpyc==0.10.1"`, then configure it with `qmt-rpyc-client init --profile office`.

The Windows server requires 64-bit Python 3.9+ and full QMT running the matching generated bridge strategy (GBK, Python 3.6 compatible).

For a source server installation:

```bat
scripts\setup.bat
.venv\Scripts\qmt-rpyc-server.exe --config .env start
```

Source scripts create an editable `.venv` using the checkout `.env`. `start` runs in the background under the current user; use `start --foreground` for debugging. Each Python environment manages one service instance.

For first installation, run `install-server.bat`. It prefers a single adjacent wheel, otherwise the pinned release (currently 0.10.1; release candidates come from TestPyPI, stable releases from PyPI), installs into `%LOCALAPPDATA%\qmt-rpyc\venv`, preserves configuration, and prints next commands. It refuses to overwrite an existing installation. Use the installed `%LOCALAPPDATA%\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe` with `start`, `stop`, `restart`, `status`, or `update` thereafter. `restart` preserves the original non-secret overrides of a running instance and uses current configuration/environment on a cold start. `status` distinguishes process state, RPC readiness and QMT connectivity; local process state remains available without RPC.

### Local updates

See [local update design](docs/design/software-update.md) for the mechanism and limits.

```bash
qmt-rpyc-client update
qmt-rpyc-server update
qmt-rpyc-server update --pre
qmt-rpyc-server update --version 0.10.1
```

Updates affect the current local Python environment only. Stable releases come from official PyPI; `--pre` or an explicit prerelease version selects official TestPyPI for qmt-rpyc, while third-party dependencies come from official PyPI. Explicit versions may downgrade. Default updates never downgrade. Unchanged versions leave the service untouched. Editable installations must be updated through Git instead.

After downloading the package and dependencies, updates drain the local service's requests and downloads for up to 60 seconds (rejecting new work with `SERVER_DRAINING / not_executed`). Timeout cancels the update and restores admission without force-killing. Configuration is retained and backed up. New processes verify the installed version and CLI loading. **Updates never start the service**; they print suggested next commands.

On Windows the command returns `scheduled` and a log path. A helper waits for the old CLI launcher and venv interpreter chain to exit before installing; `scheduled` does not mean success. Follow the printed PowerShell `Get-Content -LiteralPath "log path" -Wait` command to read the final result and recommendations (Ctrl-C after the final JSON), or use `type "log path"` in CMD. Coordinate client/server/BigQMT strategy versions when crossing MINOR versions; updating the Python package does not replace the strategy inside QMT.

### Windows update checks

For first installation, extract the complete Windows Release ZIP with the installer, `verify-install.py`, wheel and strategy. Subsequent updates use the installed executable:

```powershell
& "$env:LOCALAPPDATA\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" update
# Read the update log and check its final result.
# After the update succeeds, generate from the new installation.
& "$env:LOCALAPPDATA\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" qmt generate --output .\bigqmt_strategy.py --force
# Stop the old QMT bridge, copy/run the new GBK strategy, then start the server.
& "$env:LOCALAPPDATA\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" start
```

The managed server configuration lives in `%LOCALAPPDATA%\qmt-rpyc\config.env` (`QMT_RPYC_ADAPTER=bigqmt` by default; legacy keys in older config files are ignored silently). Client profiles use the platform configuration directory and store non-secret connection settings by default; provide credentials through `QMT_RPYC_AUTH_KEY` (or pass `--store-plaintext` to `init` to write them to the `0600` `client.toml`). When connection environment variables such as `QMT_RPYC_HOST` and `QMT_RPYC_AUTH_KEY` are set, the default profile works without a `client.toml` file.

Server environment variables override the selected configuration file (`--config PATH` or the default). Importing an existing `.env` without prompts requires `init --non-interactive --yes`.

With `.[dev]` installed, `python -m build` creates a wheel/sdist; the release workflow separately assembles the Windows ZIP. For a first server installation from PyPI:

```bat
py -3 -m pip install --index-url https://pypi.org/simple "qmt-rpyc[server]==0.10.1"
```

## Full QMT strategy deployment

Extract the complete Windows Release ZIP and run `install-server.bat`. The ZIP includes a GBK strategy using the default pipe name. For a custom pipe or a fresh strategy, generate it from the installed package without a source checkout, running QMT or RPC:

```powershell
$serverExe = "$env:LOCALAPPDATA\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe"
& $serverExe qmt generate --output .\bigqmt_strategy.py
# Put global options before qmt:
# & $serverExe --config C:\qmt\config.env qmt generate --output .\bigqmt_strategy.py --force
```

Parent directories are created automatically; overwriting requires `--force`. The pipe name comes from environment variable `QMT_RPYC_BIGQMT_PIPE`, then the selected config file, then the built-in default, matching server precedence. The file contains the installed package version and source fingerprint, without credentials or account identifiers.

Copy the file into full QMT, keep GBK encoding, and run it as a separate strategy. Stop the previous bridge before replacing it to avoid a pipe conflict. Then run server `check` and `start`, and client `check` or `self-test`. See [version rules](docs/versioning.md) for compatibility.

The release ZIP provides `python check_bigqmt_bridge.py --extended` for local read-only checks; from source use `python scripts/check_bigqmt_bridge.py --extended`. BigQMT trading uses the STOCK account supplied in each request. Installation, generation and startup never submit trades; BigQMT debug calls are restricted to a read-only allowlist.

## Persistent server data

The server uses local SQLite business tables. Eight reads accept `refresh=True` for synchronous source refresh. Only fresh, proven coverage is reusable offline; successful source calls do not automatically establish coverage. Financials lack reliable completeness evidence and continue to read the source. Unbounded or current-day dividend queries check daily freshness so future dividends are never frozen. Front adjustment can reuse raw bars for ordinary dividend/bonus events; relevant gugai events or incomplete windows require source reads. See [configuration and implementation boundaries](docs/design/persistent-cache.md).

The default cache file is `%LOCALAPPDATA%\qmt-rpyc\data.sqlite3`; custom locations use `QMT_RPYC_CACHE_PATH`. Contract and BigQMT bridge identifiers remain 9; see [version rules](docs/versioning.md) for coordinated upgrades.

## Python and CLI

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile("office") as client:
    ticks = client.market.get_ticks(["510050.SH"]).require_all()
    print(ticks["510050.SH"].last_price)
    print(client.options.get_expiry_dates("510050.SH"))
    print(client.system.get_health())
```

```bash
qmt-rpyc-client api list
qmt-rpyc-client api describe market.get_ticks
qmt-rpyc-client call --profile office market.get_ticks --payload '{"codes":["510050.SH"]}'
qmt-rpyc-client download --profile office start history --payload '{"code":"510050.SH","period":"1d"}'
qmt-rpyc-client download --profile office wait TASK_ID
qmt-rpyc-client self-test --profile office
```

`api list` prints names and purposes; `api describe` prints parameters, defaults, result models and field meanings. Use `--json` for machine-readable documentation.

Underlying lists reuse only fresh Shanghai-day cache; expired lists refresh synchronously, and failures do not return stale data. Missing trading reference fields are null. Submission does not assert a fill, and cancellation does not assert final cancellation.

Trading calls require `--confirm-trading`. Public models live in `qmt_rpyc.contracts.<domain>` and errors in `qmt_rpyc.contracts.errors`. Each batch accepts at most 500 distinct codes, preserving input order and per-item failures. Option discovery covers current, unexpired contracts only.

## BigQMT diagnostics

Set `QMT_RPYC_DEBUG=1` on the server and restart to enable the optional read-only diagnostic entry point:

```bash
qmt-rpyc-client debug --profile office describe
qmt-rpyc-client debug --profile office call context.get_full_tick --args '[["510050.SH"]]'
qmt-rpyc-client debug --profile office call bridge.transport
```

It forwards JSON arguments to allowlisted read-only strategy methods or bridge diagnostics independently of business contract negotiation. Authentication still applies, calls are never retried automatically, and native callbacks cannot be passed through JSON. Python callers use `qmt_rpyc.client.debug.DebugClient`. See [debug interface](docs/api/debug.md).

## Reliability and security

Contract names, parameters, result models and semantics participate in negotiation. RPC starts independently of the background QMT bridge connection. No order or download creation is retried after an unknown outcome. BigQMT history, financial and index-weight downloads are compatibility no-ops: full QMT manages data acquisition, and completion does not assert a download or refresh. Dates are calendar dates; instants are timezone-aware and encoded in UTC.

HMAC authenticates the socket before RPyC starts. Business payloads are strict JSON; pickle is disabled. A shared-key holder has full trust within the instance. Use a trusted internal network; HMAC does not encrypt, so untrusted networks require TLS (with per-connection worker-thread handshakes) or VPN. See [SECURITY.md](SECURITY.md).

## Validation

```bash
python -m pip install -e ".[server,dev]"
python -m pytest tests/ -v -m "not live"
bash scripts/test.sh
python scripts/dump_contract.py
```

Synthetic BigQMT bridge and local socket tests run portably on Python 3.9+. Read-only deployment tests require a configured profile and `QMT_RPYC_LIVE=1`.

This project does not distribute QMT. [MIT License](LICENSE).
