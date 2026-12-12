# qmt-rpyc

通过 Python 或命令行连接完整 QMT（BigQMT），查询行情、期权和账户数据，提交或撤销股票委托。

[English](README.en.md) · [v0.10.7](https://github.com/realqiyan/qmt-rpyc/releases/tag/v0.10.7) · [API 契约](docs/api/contract.md) · [安全说明](SECURITY.md)

## 一行安装或升级

需要 Python 3.9+（含 venv 和 pip）。在对应的电脑上选择一条命令。首次安装和以后升级用同一条，脚本自动配置当前用户的命令入口，保留已有连接配置。

**客户端 · macOS / Linux**（Bash 或 Zsh）

```bash
eval "$(curl -fsSL https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install-client.sh)"
```

**客户端 · Windows**（PowerShell）

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install-client.ps1 | Invoke-Expression
```

**服务端 · Windows**（64 位 Python，用运行 QMT 的用户打开 PowerShell，旧版自动迁移）

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/realqiyan/qmt-rpyc/master/install.ps1 | Invoke-Expression
```

客户端命令行使用独立环境，沿用原有 `client.toml`。**已有配置请跳过 `init`**，直接执行 `qmt-rpyc-client check`，指定配置可加 `--profile NAME`。只在 Python 项目里调用接口，可直接[安装 Python 包](#python-项目)。[安装脚本和升级机制](docs/design/software-update.md)

## 首次连接

### 1. 在 Windows 上启动服务

按安装提示设置监听地址，保存首次生成的密钥。默认端口为 `18812`，默认配置文件为 `%LOCALAPPDATA%\qmt-rpyc\config.env`。

```powershell
qmt-rpyc-server qmt generate --output .\bigqmt_strategy.py
```

将生成的文件以 **GBK 编码**导入完整 QMT，作为独立策略运行。替换时先停止旧策略。策略就绪后执行以下命令。

```powershell
qmt-rpyc-server check
qmt-rpyc-server start
qmt-rpyc-server status
```

### 2. 在客户端检查连接

将示例 IP 换成服务端地址，运行 `check` 前将环境变量 `QMT_RPYC_AUTH_KEY` 设为服务端密钥。如果接受将密钥明文保存在 `client.toml`，可给 `init` 加上 `--store-plaintext`，按提示输入。

```sh
qmt-rpyc-client init --host 192.168.1.20
qmt-rpyc-client check
qmt-rpyc-client self-test
```

`check` 检查服务和 QMT 连接，`self-test` 只读验证可用接口。用 `qmt-rpyc-client api list` 离线查看操作，或用 `qmt-rpyc-client api describe market.get_ticks` 查看参数和返回值。

## Python 项目

在项目的 Python 环境里执行 `python -m pip install "qmt-rpyc==0.10.7"`。下面的示例复用客户端默认配置，也可以直接设置 `QMT_RPYC_HOST` 和 `QMT_RPYC_AUTH_KEY`。

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile() as client:
    ticks = client.market.get_ticks(["510050.SH"]).require_all()
    print(ticks["510050.SH"].last_price)
```

## 日常使用

- 升级独立客户端用 `qmt-rpyc-client update`，托管服务端用 `qmt-rpyc-server update`。版本切换后服务保持停止，确认策略配套再 `start`。用 `qmt-rpyc-server rollback` 切回上一版。跨 MINOR 版本时同步更新两端和策略，详见[版本规则](docs/versioning.md)。
- 密钥授予完整访问权限。仅在可信内网使用，跨网请启用 TLS 或 VPN。交易命令需 `--confirm-trading`，结果未知时不要自动重试。

[架构](docs/design/architecture.md) · [缓存](docs/design/persistent-cache.md) · [调试接口](docs/api/debug.md) · [源码安装与测试](https://github.com/realqiyan/qmt-rpyc/blob/master/AGENTS.md#setup-run-and-test-commands) · [MIT 许可证](LICENSE)
