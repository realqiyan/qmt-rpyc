# 连接配置与维护

[首次安装](../README.md#安装) · [客户端配置](#客户端配置) · [服务端配置](#服务端配置) · [连接排查](#连接排查) · [升级与回退](#升级与回退)

## 客户端配置

命令行和 `QmtClient.connect_profile()` 默认读取 `client.toml` 中的 `default` 配置。`init` 的输出中有文件路径 `config_path`，也可以通过 `QMT_RPYC_CLIENT_CONFIG` 指定文件。

已有配置时，先查看配置名和目标地址。`show` 会遮蔽保存的密钥。

```sh
qmt-rpyc-client profile list
qmt-rpyc-client profile show default
```

### 选择密钥来源

| 场景 | 做法 |
| --- | --- |
| 在当前终端使用 | 按[首次配置](../README.md#首次配置)设置 `QMT_RPYC_AUTH_KEY`，从同一终端启动命令或 Python 程序 |
| 从 IDE 或任务调度器启动 | 给运行进程设置 `QMT_RPYC_HOST` 和 `QMT_RPYC_AUTH_KEY`。端口有变化时再设置 `QMT_RPYC_PORT`。默认连接可直接使用这些变量，无需创建配置文件 |
| 允许以明文保存密钥 | 首次执行 `init` 时加 `--store-plaintext`。命令优先保存环境变量中的密钥，未设置时提示输入。请限制 `client.toml` 的访问权限 |

同一字段优先使用本次调用显式传入的值，其次是非空环境变量，最后是配置文件。切换配置后仍连向原地址时，先检查环境变量。对同名配置重新执行 `init` 会改写该项，省略 `--store-plaintext` 会移除其中保存的密钥。

### 连接多台服务

给每台服务起一个名字。以下示例创建 `office` 配置，使用前将地址换成目标电脑的内网 IP，并提供对应的密钥。

```sh
qmt-rpyc-client init --profile office --host 192.168.1.20
qmt-rpyc-client check --profile office
```

Python 中用 `QmtClient.connect_profile("office")` 选择同一配置。查看[常用查询示例](usage.md)时，把无参数的 `connect_profile()` 换成这个调用即可。

## 服务端配置

Windows 托管安装默认使用 `%LOCALAPPDATA%\qmt-rpyc\config.env`。可用 `qmt-rpyc-server config-path` 查看路径。若选择其他文件，把 `--config 路径` 放在子命令前，生成策略、检查和启动都使用同一份配置。源码脚本使用仓库的 `.env`。

- 仅在同机连接时可监听 `127.0.0.1`。跨电脑访问时选择 Windows 电脑的内网 IP，并确认防火墙允许可信客户端访问该 TCP 端口。
- 服务端环境变量优先于配置文件。修改文件后用 `qmt-rpyc-server restart` 重启运行中的服务。若更改了 `QMT_RPYC_BIGQMT_PIPE`，还要[重新生成并导入策略](../README.md#windows-服务端)。
- 启用 TLS 时，服务端设置 `QMT_RPYC_TLS_CERT` 和 `QMT_RPYC_TLS_KEY`。客户端用 `init --ca-certs` 指定 CA 文件，连接地址须匹配证书。启用双向 TLS 时，服务端还需设置 `QMT_RPYC_TLS_CA`，客户端再提供 `--certfile` 和 `--keyfile`。两端仍使用共享密钥。

服务默认在后台运行。用 `qmt-rpyc-server status` 查看状态，用 `qmt-rpyc-server stop` 停止服务。其他配置选项见[配置示例](../.env.example)。密钥泄露时按[安全说明](../SECURITY.md)更换密钥。

## 连接排查

先在 Windows 上用 `qmt-rpyc-server status` 查看服务状态，再在客户端运行 `qmt-rpyc-client check`。根据结果定位问题。

| 现象 | 下一步 |
| --- | --- |
| 服务端显示 `stopped` | 用 `qmt-rpyc-server check` 检查配置、策略连接和端口。用 `qmt-rpyc-server start` 启动后台服务 |
| 服务端检查中 `listen_port` 失败 | 先确认服务是否已经运行。若已停止，检查监听地址是否属于本机、端口是否被其他进程占用 |
| 客户端超时或连接被拒绝 | 确认服务端 `rpc_ready` 为 `true`，核对客户端地址、端口和 Windows 防火墙。另一台电脑上的 `127.0.0.1` 指向客户端自己 |
| 认证失败 | 核对当前进程的密钥来源、所选配置和 TLS 设置。避免反复使用错误密钥触发限流 |
| `contract negotiation mismatch` | 在两端分别执行 `qmt-rpyc-client --version` 和 `qmt-rpyc-server --version`，按[版本规则](versioning.md)配套更新 |
| 客户端返回 `degraded` 或服务端检查中 `qmt_connection` 失败 | 确认完整 QMT 内的桥接策略正在运行，检查策略版本、管道名和 `health.last_connection_error`。策略恢复后服务端默认会自动重连 |

RPC 服务可在 QMT 维护期间启动。此时仍可查询健康状态，并读取[已满足缓存条件的历史数据](design/persistent-cache.md#覆盖与时效)。实时行情和账户查询需要 QMT 连接。

## 升级与回退

| 安装方式 | 升级方式 |
| --- | --- |
| 独立客户端 | `qmt-rpyc-client update`，也可以重跑[客户端安装脚本](../README.md#客户端) |
| Python 项目 | 在项目环境中更新 `qmt-rpyc` 依赖，重启使用该包的程序 |
| Windows 托管服务端 | `qmt-rpyc-server update`。从旧版迁移可重跑[服务端安装脚本](../README.md#windows-服务端) |

**在 QMT 电脑上注意命令来源。** 若只安装了托管服务端，附带的 `qmt-rpyc-client update` 也会升级服务端。用 PowerShell 的 `Get-Command qmt-rpyc-client` 查看实际入口。

托管服务端返回 `unchanged` 时，服务保持原状。切换版本时，管理器等待在途请求结束并停服。已有配置、缓存和 QMT 内运行的策略都会保留。

1. 跨 MINOR 版本时同步更新客户端、服务端和策略。用新服务端生成策略文件，输出到新文件名。停止旧策略后再导入并运行新文件。
2. 按输出的 `next_steps` 检查并启动服务，然后在客户端[检查连接](../README.md#检查连接)。
3. 若需切回保留的上一版，执行 `qmt-rpyc-server rollback`。重新确认客户端和策略与该版本配套，再检查并启动服务。回退只切换服务端软件环境。

手动 ZIP 安装、普通 Python 环境和升级失败的处理见[本机软件升级与进程管理](design/software-update.md)。
