# qmt-rpyc

通过固定的 Python 模型和操作连接完整 QMT（BigQMT）。Windows 服务端通过完整 QMT 内置策略桥与同机命名管道提供行情、资料与股票交易能力；客户端支持 Linux、macOS 和 Windows。

当前源码版本 **0.10.2**。建议客户端与服务端安装同一份构建；连接时按契约版本和指纹检查兼容性。
[English](README.en.md) · [架构](docs/design/architecture.md) · [完整接口及字段](docs/api/contract.md)

## 安装与启动

客户端与 Windows 外部服务端均支持 Python 3.9+（Windows 服务端使用 64 位 Python 3.9+），无需安装外部 `xtquant`、`numpy`、`pandas` 或 `psutil`。完整 QMT 内置策略由服务端生成，保持 GBK 编码并兼容 QMT 内置 Python 3.6。

客户端可直接安装：`python -m pip install "qmt-rpyc==0.10.2"`，然后使用 `qmt-rpyc-client init --profile office` 配置连接。

```bash
# 源码安装客户端
scripts/setup.sh
source .venv/bin/activate
qmt-rpyc-client init --profile office
qmt-rpyc-client check --profile office
```

```bat
REM Windows 源码安装服务端
scripts\setup.bat
.venv\Scripts\qmt-rpyc-server.exe --config .env start
```

源码脚本创建 `.venv` 并使用仓库 `.env`。服务端 `start` 默认在当前用户下后台运行；调试使用 `start --foreground`。一个 Python 环境管理一个服务实例，多实例使用不同虚拟环境。

Windows 首次安装运行 `install-server.bat`。同目录唯一 wheel 优先，否则安装脚本固定的版本（当前 0.10.2；rc 版本从 TestPyPI 获取，正式版本从 PyPI 获取）。安装器仅用于首次安装，将包安装到 `%LOCALAPPDATA%\qmt-rpyc\venv`，保留已有配置，输出后续命令。已安装环境使用以下入口，不再重复运行安装器：

```bat
"%LOCALAPPDATA%\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" start
"%LOCALAPPDATA%\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" status
"%LOCALAPPDATA%\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" stop
"%LOCALAPPDATA%\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" restart
```

`status` 区分本机进程状态、RPC 就绪和 QMT 连接；RPC 不可用时仍可查询本机状态。运行中执行 `restart` 会沿用原配置及非密钥环境覆盖值；未运行时冷 `restart` 使用当前配置与环境变量。后台日志路径由 `start/status` 输出。本期不提供系统服务、开机自启或崩溃自动拉起。

### 本机升级

升级机制与限制见[本机软件升级设计](docs/design/software-update.md)。

```bash
qmt-rpyc-client update
qmt-rpyc-server update
qmt-rpyc-server update --pre
qmt-rpyc-server update --version 0.10.2
```

默认升级到官方 PyPI 最新稳定版；`--pre` 或明确指定预发布版本时，从官方 TestPyPI 获取目标包，第三方依赖始终从官方 PyPI 获取。允许指定旧版本降级，不因旧版本缺少后台管理能力而拒绝。默认不会降级，版本无变化时不停止服务。editable 源码安装应通过 Git 更新，`update` 会拒绝覆盖它。

两个命令升级各自本机的当前 Python 环境，不升级远端。客户端命令若发现同环境的服务实例，也会协调停机。下载和依赖准备完成后，停止接收新业务请求（排空期间返回 `SERVER_DRAINING / not_executed`），最多等待 60 秒让请求及下载任务结束；超时取消升级并恢复接收请求，不强杀。升级保留配置并备份服务端配置文件；新进程验证版本和命令加载，**不会自动启动服务**，只输出下一步推荐命令。QMT 断线不影响安装成功判定，安装/验证失败明确报告阶段且不自动回滚。

Windows 为释放运行中的 CLI 可执行文件，命令先返回 `scheduled` 和日志路径，独立辅助进程等原命令及 venv 启动链退出后执行升级；`scheduled` 不代表安装成功。按输出的 PowerShell `Get-Content -LiteralPath "日志路径" -Wait` 查看最终结果和启动建议，看到最终 JSON 后按 Ctrl-C 结束日志查看。也可在 CMD 中用 `type "日志路径"` 查看。跨 MINOR 升降级需要配套更新客户端、服务端及 BigQMT 策略；Python 包更新不会替换 QMT 内的策略。

### Windows 更新与配置

首次安装时完整解压 Windows Release ZIP，保留安装器、`verify-install.py`、wheel 和策略文件。后续通过已安装的命令升级，例如 PowerShell：

```powershell
& "$env:LOCALAPPDATA\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" update
# 根据输出查看升级日志，确认最终结果。
# 升级成功后，从新安装包生成策略；文件已存在时加 --force。
& "$env:LOCALAPPDATA\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" qmt generate --output .\bigqmt_strategy.py --force
# 在 QMT 内停止旧策略，复制并运行新策略（GBK），再启动外部服务。
& "$env:LOCALAPPDATA\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe" start
```

安装器中的 `verify-install.py` 用于首次安装及发布包验收；日常启动和升级不依赖旧 ZIP 附带的策略文件。环境变量仍优先于配置文件。PowerShell 调用带引号的路径需要 `&`，环境变量写作 `$env:LOCALAPPDATA`；`%LOCALAPPDATA%` 是 CMD 语法。

安装包服务端默认配置位于 `%LOCALAPPDATA%\qmt-rpyc\config.env`（默认适配器为 `QMT_RPYC_ADAPTER=bigqmt`，桥接变量与默认值见 `.env.example`）。旧配置文件中残留的历史键会被静默忽略。客户端 profile 使用系统配置目录，默认仅保存非敏感连接参数，认证密钥通过 `QMT_RPYC_AUTH_KEY` 环境变量提供（如需写入 `0600` 权限的 `client.toml`，可在 `init` 时显式传入 `--store-plaintext`）；设置 `QMT_RPYC_HOST`、`QMT_RPYC_AUTH_KEY` 等环境变量后也可不建 profile 直接使用默认配置连接。客户端配置优先级为命令行、环境变量、profile、默认值。服务端使用 `--config` 指定的文件或默认配置文件，环境变量覆盖文件值。非交互初始化导入已有 `.env` 时需同时提供 `--non-interactive --yes`。

安装 `.[dev]` 后可用 `python -m build` 构建 wheel/sdist，在两端安装同一个 wheel；该命令不生成 Windows ZIP。ZIP 由发布工作流组装。正式版发布到 PyPI，首次安装服务端：

```bat
py -3 -m pip install --index-url https://pypi.org/simple "qmt-rpyc[server]==0.10.2"
```

## 完整 QMT 策略部署

Windows 发布 ZIP 包含默认管道名的 GBK `bigqmt_strategy.py`。首次安装完整解压 ZIP，执行 `install-server.bat`。如果使用自定义管道或需要重新生成，安装后的命令即可完成，无需源码仓库、运行中的 QMT 或 RPC：

```powershell
$serverExe = "$env:LOCALAPPDATA\qmt-rpyc\venv\Scripts\qmt-rpyc-server.exe"
& $serverExe qmt generate --output .\bigqmt_strategy.py
# 使用其他配置文件时，--config 必须放在 qmt 前：
# & $serverExe --config C:\qmt\config.env qmt generate --output .\bigqmt_strategy.py --force
```

输出父目录自动创建，覆盖须显式加 `--force`。管道名按环境变量 `QMT_RPYC_BIGQMT_PIPE`、所选配置文件、内置默认值的顺序确定，与服务端保持一致。生成文件含安装包版本和源码指纹，不包含认证密钥或账户。

将文件复制到完整 QMT，保持 GBK 编码并作为独立策略运行；替换前停止旧桥接策略，避免同名管道冲突。然后执行服务端 `check`、`start`，客户端执行 `check` 或 `self-test`。版本配套规则见[版本规则](docs/versioning.md)。

发布 ZIP 内可执行 `python check_bigqmt_bridge.py --extended` 做本机只读自检；源码仓库对应 `python scripts/check_bigqmt_bridge.py --extended`。BigQMT 交易使用请求中指定的 STOCK 账户；安装、生成与启动不会自动下单。BigQMT 调试调用仅开放只读白名单。

## 服务端持久数据

服务端使用本机 SQLite 保存业务数据，八个读取接口支持 `refresh=True` 同步回源。有效且覆盖已确认的数据可离线复用；未知覆盖不会因为调用成功就变成缓存命中。财报尚无可靠完整性证据，会保存观测并继续回源。无界或含当日的分红查询按日校验时效，不冻结未来新增分红。前复权可复用普通分红送转下的原始行情；相关股改事件或缺行窗口会回源。详见[配置与实现状态](docs/design/persistent-cache.md)。

默认缓存文件为 `%LOCALAPPDATA%\qmt-rpyc\data.sqlite3`，自定义位置见 `QMT_RPYC_CACHE_PATH`。公共契约及 BigQMT 桥编号均为 9；客户端、服务端及策略的兼容规则见[版本规则](docs/versioning.md)。

## Python 使用

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile("office") as client:
    ticks = client.market.get_ticks(["510050.SH"]).require_all()
    print(ticks["510050.SH"].last_price)
    dates = client.options.get_expiry_dates("510050.SH")
    if dates.dates:
        chain = client.options.get_option_chain("510050.SH", dates.dates[0])
        details = client.options.get_contract_details(chain.contract_codes[:500])
        print(details.require_all())
    print(client.system.get_health())
```

期权标的列表只复用上海当天的有效缓存；过期后同步回源，失败不返回过期值。交易参考字段缺失时为 `None`。下单返回不代表成交，撤单返回只代表发出信号，最终以柜台回报为准。

模型从 `qmt_rpyc.contracts.options`、`market`、`trading` 等业务模块导入；异常位于 `qmt_rpyc.contracts.errors`。批量上限 500，每个输入都有对应结果，`require_all()` 在任一失败时抛错。期权发现只覆盖当前尚未到期合约。

## CLI

```bash
qmt-rpyc-client api list
qmt-rpyc-client api describe market.get_ticks
qmt-rpyc-client call --profile office market.get_ticks --payload '{"codes":["510050.SH"]}'
qmt-rpyc-client download --profile office start history --payload '{"code":"510050.SH","period":"1d"}'
qmt-rpyc-client download --profile office status TASK_ID
qmt-rpyc-client download --profile office wait TASK_ID
qmt-rpyc-client self-test --profile office
```

`api list` 默认只显示名称和用途；`api describe` 显示参数、默认值、返回模型及字段含义。加 `--json` 输出机器可读说明。

CLI 交易操作要求 `--confirm-trading`。请求文件使用 `{"operation":"...","payload":{...}}`，通过 `--request` 读取。`api` 根据本地权威契约工作；`check` 报告远端健康和可用性。

## BigQMT 调试入口

服务端设置 `QMT_RPYC_DEBUG=1` 并重启后，可使用独立调试入口查看策略侧方法描述、调用白名单只读方法或检查桥接状态：

```bash
qmt-rpyc-client debug --profile office describe
qmt-rpyc-client debug --profile office call context.get_full_tick --args '[["510050.SH"]]'
qmt-rpyc-client debug --profile office call bridge.transport
```

默认关闭、沿用认证、不参与稳定业务契约。调用仅限只读白名单，不自动重试，不能传递原生回调。
Python 使用 `qmt_rpyc.client.debug.DebugClient`；完整限制和示例见[调试接口](docs/api/debug.md)。

## 运行与可靠性

RPC 独立启动，BigQMT 管道连接在后台心跳探测与恢复；维护期间仍可协商、读取健康状态及访问已证离线缓存。连接未就绪时明确拒绝，不排队重放。认证配置无效或端口占用直接导致启动失败。

日期和时刻分别为 `date` 与带时区的 `datetime`，传输时刻统一 UTC。价格和金额保持来源精度；不会补零、自动四舍五入或把无效记录静默丢弃。

下单、撤单及下载创建在结果未知时禁止自动重试。BigQMT 的历史行情、财报和指数权重下载为兼容空实现，数据由完整 QMT 自身获取，任务完成不代表发起了下载或刷新。历史数据覆盖、源量纲及维护期间的行为限制见[架构](docs/design/architecture.md#启动安全与验收)。

## 安全

HMAC 在 RPyC 建连前完成认证，业务消息仅使用 JSON，禁用 pickle。共享密钥持有者对服务实例及其账户数据拥有完整信任。HMAC 不加密流量，部署限定在受信任内部网络；不可信网络需要 TLS 或 VPN。详见 [SECURITY.md](SECURITY.md)。

## 开发验证

```bash
python -m pip install -e ".[server,dev]"
python -m pytest tests/ -v -m "not live"
bash scripts/test.sh
python scripts/dump_contract.py
```

合成 BigQMT 桥接与本地真实 RPC 测试可跨平台在 Python 3.9+ 运行。实际部署只读验收需配置客户端 profile，并设置 `QMT_RPYC_LIVE=1` 后运行 `tests/test_live_integration.py`。

本项目不分发 QMT，不提供投资建议。许可证为 [MIT](LICENSE)。
