# [qmt-rpyc](https://github.com/realqiyan/qmt-rpyc)

Use Python or the command line on macOS, Linux, or Windows to access full QMT (BigQMT). Query quotes, daily bars, option chains, financial reports, and account data, or submit and cancel stock orders. Only the Windows server needs to run QMT.

[Install](#install) · [Usage](#usage) · [Architecture and implementation](#architecture-and-implementation) · [中文](README.md) · [Latest release](https://github.com/realqiyan/qmt-rpyc/releases/latest) · [MIT](LICENSE)

## Install

Both machines need Python 3.9+ with venv and pip. Set up the server first. If the server is running, go straight to the [client](#client). If you already have a connection profile, [check the connection](#check-the-connection).

### Windows server

Open PowerShell under the Windows account that runs QMT. Use **64-bit Python**.

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install.ps1 | Invoke-Expression
```

Choose a private IP address the client can reach. The default port is `18812`. Press Enter to generate a key and save the `auth_key_once` value securely for the client.

> **The key grants full access to the instance, including trading.** Deploy on a trusted LAN. Use TLS or a VPN across untrusted networks. See the [security policy](SECURITY.md).

Generate the bridge strategy in a writable directory.

```powershell
qmt-rpyc-server qmt generate --output .\bigqmt_strategy.py
```

Import this file into full QMT with **GBK encoding** and run it as a standalone strategy. When the strategy log shows `QMT_RPYC_BRIDGE ready`, return to PowerShell to check the local environment and start the server.

```powershell
qmt-rpyc-server check
qmt-rpyc-server start
qmt-rpyc-server status
```

When `rpc_ready` is `true`, the server can accept requests. Use `status` while it is running. Run `check` before startup because it tests whether the port is free.

### Client

Choose one installation method. The managed Windows server already includes the CLI, so you can skip the CLI installation on that machine.

**macOS or Linux CLI** (Bash or Zsh)

```bash
eval "$(curl -fsSL https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install-client.sh)"
```

**Windows CLI** (PowerShell)

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install-client.ps1 | Invoke-Expression
```

**For a Python project**, install the package in the project's virtual environment. The package also provides the `qmt-rpyc-client` command.

```sh
python -m pip install qmt-rpyc
```

To connect to an older server, run `qmt-rpyc-server --version` on the server. In your project, run `python -m pip install "qmt-rpyc==X.Y.Z"` with `X.Y.Z` replaced by the reported version.

The CLI installers use a dedicated environment. Rerun the relevant script to upgrade and keep existing settings. After switching server versions, start the service manually. See [upgrades and rollback](docs/setup.md#升级与回退) (Chinese).

## Usage

### First connection

Replace the sample IP with the server address and confirm the port when prompted. Skip `init` if you already have a profile.

```sh
qmt-rpyc-client init --host 192.168.1.20
```

By default the client reads `QMT_RPYC_AUTH_KEY` from the environment. Run the command for your shell, paste the server key, and press Enter. Input stays hidden.

**Bash or Zsh**

```bash
read -rs QMT_RPYC_AUTH_KEY && export QMT_RPYC_AUTH_KEY
```

**PowerShell**

```powershell
$secret = Read-Host 'QMT_RPYC_AUTH_KEY' -AsSecureString
$env:QMT_RPYC_AUTH_KEY = [System.Net.NetworkCredential]::new('', $secret).Password
```

Set the key again in each new shell. To save it in plaintext in `client.toml`, add `--store-plaintext` to `init`. You can also set `QMT_RPYC_HOST` and `QMT_RPYC_AUTH_KEY` without creating a default profile. See [client configuration](docs/setup.md#客户端配置) (Chinese).

### Check the connection

This command uses the default profile. Add `--profile NAME` for a named profile.

```sh
qmt-rpyc-client check
```

A status of `"ok"` means both connections are up. If you see `"degraded"`, the server is reachable but disconnected from QMT. Check the bridge strategy and `health.last_connection_error`. See [troubleshooting](docs/setup.md#连接排查) (Chinese). Run `qmt-rpyc-client self-test` for additional read-only checks.

### Get a quote

Pick one example to retrieve the latest snapshot for `510050.SH`. Read `last_price` alongside `observed_at` to see when the source observed the price.

**Bash or Zsh**

```bash
qmt-rpyc-client call market.get_ticks --payload '{"codes":["510050.SH"]}'
```

**PowerShell** can pass JSON through standard input to preserve the quotes.

```powershell
'{"operation":"market.get_ticks","payload":{"codes":["510050.SH"]}}' | qmt-rpyc-client call --request -
```

The CLI returns one item per code. Check `items[0].status` and read `value` for a successful quote or `error` for a failure.

**Python** shares the default profile with the CLI.

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile() as client:
    ticks = client.market.get_ticks(["510050.SH"]).require_all()
    tick = ticks["510050.SH"]
    print(tick.observed_at, tick.last_price)
```

- Try [batch quotes, daily bars, option chains, and account queries](docs/usage.md) (Chinese).
- Run `qmt-rpyc-client api list` offline to browse operations or `qmt-rpyc-client api describe market.get_ticks` to inspect inputs and results. The [API contract](docs/api/contract.md) (Chinese) covers dates, errors, and order semantics.
- The CLI requires `--confirm-trading` to submit or cancel orders. If the outcome is `unknown`, check the order records. Never retry automatically.

## Architecture and implementation

```text
Python / CLI  ── RPyC + JSON ──►  Windows server  ── local named pipe ──►  QMT strategy
                                       │
                                       └── SQLite cache
```

The server validates each request and calls the BigQMT adapter. The quote above comes directly from QMT. For historical daily bars the server first checks cache coverage and freshness. It can serve verified, valid history while the strategy is disconnected.

The design and API guides below are in Chinese. The source setup instructions are in English.

| Question | Guide |
| --- | --- |
| How does a quote request travel through the system? | [Request path and modules](docs/design/architecture.md) |
| Which data stays available offline? How are prices adjusted? | [Persistent cache](docs/design/persistent-cache.md) |
| How do upgrades handle active requests and previous versions? | [Process management and upgrades](docs/design/software-update.md) · [Versioning](docs/versioning.md) |
| How can I inspect the strategy or work on the code? | [Diagnostics](docs/api/debug.md) · [Source setup and tests](https://github.com/realqiyan/qmt-rpyc/blob/master/AGENTS.md#setup-run-and-test-commands) |
