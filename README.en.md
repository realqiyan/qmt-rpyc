# qmt-rpyc

Use Python or the command line to connect to full QMT (BigQMT), query market, option and account data, and submit or cancel stock orders.

[中文](README.md) · [v0.10.7](https://github.com/realqiyan/qmt-rpyc/releases/tag/v0.10.7) · [API contract](docs/api/contract.md) · [Security](SECURITY.md)

## Install or update with one command

Use Python 3.9+ with venv and pip. Pick one command for each machine and repeat it for future upgrades. The scripts set up commands for the current user and preserve existing connection settings.

**Client on macOS or Linux** (Bash or Zsh)

```bash
eval "$(curl -fsSL https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install-client.sh)"
```

**Client on Windows** (PowerShell)

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install-client.ps1 | Invoke-Expression
```

**Server on Windows** (64-bit Python, PowerShell under the account that runs QMT, automatic migration)

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install.ps1 | Invoke-Expression
```

The CLI uses its own environment and keeps your existing `client.toml`. **Already configured?** Skip `init` and run `qmt-rpyc-client check`. For a named profile, add `--profile NAME`. For library use only, see [Python projects](#python-projects). [Installer details](docs/design/software-update.md).

## First connection

### 1. Start the Windows server

Follow the setup prompts to choose the listen address and save the generated key. The default port is `18812` and the default configuration file is `%LOCALAPPDATA%\qmt-rpyc\config.env`.

```powershell
qmt-rpyc-server qmt generate --output .\bigqmt_strategy.py
```

Import the generated file into full QMT with **GBK encoding** and run it as a standalone strategy. Stop the old strategy before replacing it. Then run the following commands.

```powershell
qmt-rpyc-server check
qmt-rpyc-server start
qmt-rpyc-server status
```

### 2. Check the client connection

Replace the example IP with your server address. Set `QMT_RPYC_AUTH_KEY` to the server key before running `check`. To store it in plaintext in `client.toml`, add `--store-plaintext` to `init` and enter it when prompted.

```sh
qmt-rpyc-client init --host 192.168.1.20
qmt-rpyc-client check
qmt-rpyc-client self-test
```

`check` tests the server and QMT connection. `self-test` runs read-only probes. Use `qmt-rpyc-client api list` to browse operations offline or `qmt-rpyc-client api describe market.get_ticks` to see parameters and results.

## Python projects

Run `python -m pip install "qmt-rpyc==0.10.7"` in the project's Python environment. This example reads the default client profile. You can also set `QMT_RPYC_HOST` and `QMT_RPYC_AUTH_KEY` directly.

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile() as client:
    ticks = client.market.get_ticks(["510050.SH"]).require_all()
    print(ticks["510050.SH"].last_price)
```

## Everyday use

- Run `qmt-rpyc-client update` for the standalone client or `qmt-rpyc-server update` for the managed server. After switching versions, check strategy compatibility and run `start`. Use `qmt-rpyc-server rollback` to select the previous installation. Coordinate both ends and the strategy across minor versions. See [versioning](docs/versioning.md).
- The key grants full access. Use a trusted LAN, TLS or a VPN. Trading commands require `--confirm-trading`. Never automatically retry a transaction with an unknown outcome.

[Architecture](docs/design/architecture.md) · [Cache](docs/design/persistent-cache.md) · [Diagnostics](docs/api/debug.md) · [Source setup and tests](https://github.com/realqiyan/qmt-rpyc/blob/master/AGENTS.md#setup-run-and-test-commands) · [MIT license](LICENSE)
