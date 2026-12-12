# [qmt-rpyc](https://github.com/realqiyan/qmt-rpyc)

在 macOS、Linux 或 Windows 上，用 Python 或命令行访问完整 QMT（BigQMT）。你可以查询行情、日 K、期权链、财报和账户数据，也可以提交或撤销股票委托。只需在 Windows 服务端运行 QMT。

[安装](#安装) · [使用](#使用) · [架构设计与实现](#架构设计与实现) · [English](README.en.md) · [最新正式版](https://github.com/realqiyan/qmt-rpyc/releases/latest) · [MIT](LICENSE)

## 安装

两端都需要 Python 3.9+、venv 和 pip。首次部署先装服务端，再装客户端。已有服务可直接[安装客户端](#客户端)，已有连接配置可跳到[检查连接](#检查连接)。

### Windows 服务端

使用运行 QMT 的 Windows 账户打开 PowerShell，确保安装了 **64 位 Python**。

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install.ps1 | Invoke-Expression
```

按提示选择客户端能访问的内网地址，默认端口为 `18812`。按回车生成密钥，妥善保存输出中的 `auth_key_once`，连接时会用到。

> **持有密钥即可访问该实例的全部数据和交易功能。** 仅在可信内网部署，跨网使用 TLS 或 VPN。详见[安全说明](SECURITY.md)。

在可写目录中生成桥接策略。

```powershell
qmt-rpyc-server qmt generate --output .\bigqmt_strategy.py
```

将文件以 **GBK 编码**导入完整 QMT，作为独立策略运行。看到策略日志中的 `QMT_RPYC_BRIDGE ready` 后，回到 PowerShell 检查本机环境并启动服务。

```powershell
qmt-rpyc-server check
qmt-rpyc-server start
qmt-rpyc-server status
```

`rpc_ready` 为 `true` 表示服务已能接收请求。服务运行期间用 `status` 查看状态，启动前才用 `check` 检查端口是否空闲。

### 客户端

按用途选一种安装方式。Windows 托管服务端已附带命令行客户端，同机使用命令行可跳过这一步。

**macOS / Linux 命令行**（Bash 或 Zsh）

```bash
eval "$(curl -fsSL https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install-client.sh)"
```

**Windows 命令行**（PowerShell）

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install-client.ps1 | Invoke-Expression
```

**Python 项目**请在项目的虚拟环境中安装。包内也提供 `qmt-rpyc-client` 命令。

```sh
python -m pip install qmt-rpyc
```

如果要连接旧版服务端，先在服务端运行 `qmt-rpyc-server --version`，再用 `python -m pip install "qmt-rpyc==X.Y.Z"` 安装配套版本。将 `X.Y.Z` 换成查到的版本号。

命令行安装脚本使用独立环境。再次运行对应脚本即可升级，已有配置会保留。服务端切换版本后需手动启动。详见[升级与回退](docs/setup.md#升级与回退)。

## 使用

### 首次配置

将示例 IP 换成服务端的监听地址，按提示确认端口。已有配置请跳过 `init`。

```sh
qmt-rpyc-client init --host 192.168.1.20
```

默认从环境变量 `QMT_RPYC_AUTH_KEY` 读取密钥。在当前终端执行对应命令，再粘贴服务端密钥并回车。输入时不会回显。

**Bash / Zsh**

```bash
read -rs QMT_RPYC_AUTH_KEY && export QMT_RPYC_AUTH_KEY
```

**PowerShell**

```powershell
$secret = Read-Host 'QMT_RPYC_AUTH_KEY' -AsSecureString
$env:QMT_RPYC_AUTH_KEY = [System.Net.NetworkCredential]::new('', $secret).Password
```

新终端需要重新提供密钥。若要保存密钥、使用命名配置或仅通过环境变量连接，见[客户端配置](docs/setup.md#客户端配置)。

### 检查连接

以下命令使用默认配置。使用命名配置时，加上 `--profile NAME`。

```sh
qmt-rpyc-client check
```

返回 `"status": "ok"` 表示客户端已连到服务，服务也已连到 QMT。`"degraded"` 表示服务可达，但 QMT 尚未连上，见[连接排查](docs/setup.md#连接排查)。用 `qmt-rpyc-client self-test` 只读检查更多接口。

### 查询行情

任选一种方式查询 `510050.SH` 的行情快照。`last_price` 是最新价，`observed_at` 是这笔报价的时间。

**Bash / Zsh**

```bash
qmt-rpyc-client call market.get_ticks --payload '{"codes":["510050.SH"]}'
```

**PowerShell** 通过标准输入传递 JSON，避免引号被命令行解析。

```powershell
'{"operation":"market.get_ticks","payload":{"codes":["510050.SH"]}}' | qmt-rpyc-client call --request -
```

命令行结果按代码逐项返回。查看 `items[0].status`，成功时从 `value` 读取报价，失败时查看 `error`。

**Python** 与命令行共用默认连接配置。

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile() as client:
    ticks = client.market.get_ticks(["510050.SH"]).require_all()
    tick = ticks["510050.SH"]
    print(tick.observed_at, tick.last_price)
```

- [常用查询示例](docs/usage.md)包括批量行情、日 K、期权链和账户查询。
- 用 `qmt-rpyc-client api list` 离线浏览接口，用 `qmt-rpyc-client api describe market.get_ticks` 查看参数和返回字段。日期、错误和交易语义见 [API 契约](docs/api/contract.md)。
- 命令行下单、撤单需要 `--confirm-trading`。结果为 `unknown` 时先核对委托，禁止自动重试。

## 架构设计与实现

```text
Python / CLI  ── RPyC + JSON ──►  Windows 服务端  ── 同机命名管道 ──►  QMT 内置策略
                                       │
                                       └── SQLite 持久缓存
```

服务端校验请求并调用 BigQMT 适配器。上面的行情快照直接向 QMT 查询。读取历史日 K 时，服务端先检查缓存的覆盖范围和时效。即使策略暂时断开，仍可读取已验证且有效的历史数据。

| 想了解的问题 | 阅读入口 |
| --- | --- |
| 一次行情请求经过哪些模块？ | [请求路径与模块分工](docs/design/architecture.md) |
| 哪些数据可以离线读取？复权如何计算？ | [持久缓存设计](docs/design/persistent-cache.md) |
| 升级时如何处理在途请求和旧版本？ | [进程管理与升级机制](docs/design/software-update.md) · [版本规则](docs/versioning.md) |
| 如何排查策略或修改源码？ | [调试接口](docs/api/debug.md) · [源码安装与测试](https://github.com/realqiyan/qmt-rpyc/blob/master/AGENTS.md#setup-run-and-test-commands) |
