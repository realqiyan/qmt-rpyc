# qmt-rpyc

通过固定的 Python 模型和操作连接完整 QMT（BigQMT）。Windows 服务端通过内置策略桥与本地命名管道提供行情、资料与股票交易能力；客户端支持 Linux、macOS 和 Windows。

当前版本 **0.10.7**（建议客户端、服务端与策略保持同一构建）。
[English](README.en.md) · [架构](docs/design/architecture.md) · [接口契约](docs/api/contract.md) · [版本规则](docs/versioning.md) · [持久缓存](docs/design/persistent-cache.md) · [升级设计](docs/design/software-update.md) · [安全](SECURITY.md)

## 安装与配置

客户端与 Windows 服务端均要求 Python 3.9+（Windows 服务端需 64 位 Python 3.9+），无需安装外部 `xtquant`、`numpy`、`pandas` 或 `psutil`。

### 客户端

```bash
python -m pip install "qmt-rpyc==0.10.7"
qmt-rpyc-client init --profile office --host <server-ip>
export QMT_RPYC_AUTH_KEY='<server-auth-key>'
qmt-rpyc-client check --profile office
```

Profile 默认仅保存非敏感连接参数，密钥通过 `QMT_RPYC_AUTH_KEY` 环境变量读取（如需写入 `0600` 权限的 `client.toml`，在 `init` 时传入 `--store-plaintext`）。设置 `QMT_RPYC_HOST`、`QMT_RPYC_AUTH_KEY` 后也可不建 profile 直接连接。优先级：命令行 > 环境变量 > profile > 默认值。

### Windows 服务端

完整解压带新版安装器的 Windows ZIP。**首次安装**运行 `install-server.bat`。安装器优先使用随包 wheel，缺少时下载固定版本，并保留已有配置。

**现有安装**在解压目录打开 PowerShell，按原安装方式选择一条命令迁移一次。迁移会安装随包版本，保留原环境供回退。

```powershell
.\install-server.bat --migrate (Get-Command qmt-rpyc-server).Source  # 原来通过 PATH 使用 pip 安装的命令
.\install-server.bat --migrate                                      # 原来使用默认托管 venv
```

也可直接从 PyPI 安装或使用源码环境：

```bat
REM PyPI 安装
py -3 -m pip install "qmt-rpyc[server]==0.10.7"

REM 源码安装（创建 .venv 并使用仓库 .env）
scripts\setup.bat
.venv\Scripts\qmt-rpyc-server.exe --config .env start
```

托管安装或迁移完成后，用固定入口管理服务。下方别名对当前 PowerShell 窗口生效。长期使用可将 `%LOCALAPPDATA%\qmt-rpyc\bin` 放在 PATH 中原 Python Scripts 目录之前。安装器保留原 PATH。

```powershell
Set-Alias qmt-rpyc-server "$env:LOCALAPPDATA\qmt-rpyc\bin\qmt-rpyc-server.cmd"
qmt-rpyc-server --version
qmt-rpyc-server start
qmt-rpyc-server status
qmt-rpyc-server stop
qmt-rpyc-server restart
```

托管服务端默认配置位于 `%LOCALAPPDATA%\qmt-rpyc\config.env`（可用 `--config PATH` 指定，环境变量优先于配置文件；桥接变量见 `.env.example`）。

## 完整 QMT 策略部署

Windows Release ZIP 内置默认管道名的 GBK `bigqmt_strategy.py`。如需自定义管道或升级后重新生成（无需源码或运行中的 QMT）：

```powershell
$serverExe = "$env:LOCALAPPDATA\qmt-rpyc\bin\qmt-rpyc-server.cmd"
& $serverExe qmt generate --output .\bigqmt_strategy.py --force
```

将生成的文件以 **GBK 编码**导入完整 QMT 并作为独立策略运行（替换前先停止旧策略避免管道冲突），然后执行服务端 `check`、`start` 及客户端 `check` / `self-test`。

## 本机升级

```powershell
qmt-rpyc-server update
qmt-rpyc-server update --pre
qmt-rpyc-server update --version 0.10.7
qmt-rpyc-server rollback
```

托管入口先在新环境安装并验证，成功后才排空、停服并切换。当前终端直接显示最终结果。`unchanged` 不改变服务状态。`updated` 或 `rolled_back` 后，确认 BigQMT 策略配套，再执行 `check`、`start`。`rollback` 切回上一环境，配置和缓存保持不变。遇到 `command.lock` 被占用时，等待其他管理命令结束，保留锁文件。

默认使用 PyPI 稳定版，`--pre` 使用 TestPyPI，`--version` 允许精确降级。跨 MINOR 版本时同步更新客户端、服务端和策略。仅需修复管理器时，先退出其他管理命令，再从新版 ZIP 执行 `install-server.bat --repair-manager`。

普通安装在原环境升级。Windows 使用目标环境的 `python -m qmt_rpyc.cli.client update` 或 `python -m qmt_rpyc.cli.server update`，Linux 和 macOS 也可用 `qmt-rpyc-client update`。editable 源码安装通过 Git 更新。详见[升级设计](docs/design/software-update.md)与[版本规则](docs/versioning.md)。

## Python 与 CLI 使用

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile("office") as client:
    ticks = client.market.get_ticks(["510050.SH"]).require_all()
    print(ticks["510050.SH"].last_price)
    print(client.options.get_expiry_dates("510050.SH"))
    print(client.system.get_health())
```

模型位于 `qmt_rpyc.contracts.<domain>`，异常位于 `qmt_rpyc.contracts.errors`。批量请求上限 500 个合约，保留输入顺序与逐项错误，`require_all()` 在任一项失败时抛错。

```bash
qmt-rpyc-client api list
qmt-rpyc-client api describe market.get_ticks
qmt-rpyc-client call --profile office market.get_ticks --payload '{"codes":["510050.SH"]}'
qmt-rpyc-client self-test --profile office
```

- 所有子命令均支持 `--help` 查看参数与示例；`api` 命令可离线查询本地契约（加 `--json` 输出机器可读格式）。
- 交易类 CLI 调用须显式传入 `--confirm-trading`；下单返回不代表成交，撤单返回仅表示已发信号。
- 服务端开启 `QMT_RPYC_DEBUG=1` 后，可通过 `qmt-rpyc-client debug` 或 `DebugClient` 调用只读调试白名单，详见[调试接口](docs/api/debug.md)。

## 缓存、可靠性与安全

- **持久缓存**：服务端默认使用 `%LOCALAPPDATA%\qmt-rpyc\data.sqlite3`（可通过 `QMT_RPYC_CACHE_PATH` 自定义）缓存业务数据，8 个读取接口支持 `refresh=True` 同步回源，详见[持久缓存](docs/design/persistent-cache.md)。
- **可靠性**：RPC 独立于 QMT 管道启动并在后台自动探测恢复；写操作结果未知时禁止自动重试；BigQMT 下历史/财务/权重下载接口为兼容空实现。详见[架构](docs/design/architecture.md)。
- **安全**：建连前使用 HMAC-SHA256 认证，传输仅用严格 JSON（禁用 pickle）。HMAC 不加密流量，仅限受信任内网部署；跨不可信网络请启用 TLS/mTLS 或 VPN，详见 [SECURITY.md](SECURITY.md)。

## 开发与测试

```bash
scripts/setup.sh && source .venv/bin/activate
python -m pip install -e ".[server,dev]"
python -m pytest tests/ -v -m "not live"
bash scripts/test.sh
```

非 live 测试基于合成 BigQMT 桥接，可在 Linux/macOS/Windows 的 Python 3.9+ 上运行。线上只读验收需配置 profile 并设置 `QMT_RPYC_LIVE=1` 运行 `tests/test_live_integration.py`。

本项目不分发 QMT，不提供投资建议。许可证：[MIT](LICENSE)。
