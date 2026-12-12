# 本机软件升级与进程管理

独立客户端 CLI 使用当前用户的专用环境。Windows 托管服务采用独立管理入口和并排安装，升级时排空本机在途工作，升级成功后由用户启动服务。普通 Python 环境保留原地升级。操作步骤见[首次安装](../../README.md#安装)和[升级与回退](../setup.md#升级与回退)，版本配套见[版本规则](../versioning.md)。

## 选择依据

Windows 的 console-script 启动器在执行期间可能无法被 pip 替换。后台进程必须等待父命令退出，终端只能报告是否已移交。管理锁争用、子进程退出和启动超时出现在同一等待阶段。延长等待仍可能在终端报错后执行安装。

托管入口独立于业务环境，可以在旧服务运行期间完成新版本安装和检查，也能在当前版本无法导入时回退。代价是额外的管理环境、保留上一版的磁盘空间和一次入口迁移。普通安装可能与其他 Python 应用共享依赖，保留其环境和导入路径。editable 安装由源码工作流管理。

## 独立客户端

[macOS / Linux 脚本](https://github.com/realqiyan/qmt-rpyc/blob/master/install-client.sh)和 [Windows 脚本](https://github.com/realqiyan/qmt-rpyc/blob/master/install-client.ps1)分别在 `~/.local/share/qmt-rpyc-client` 和 `%LOCALAPPDATA%\qmt-rpyc-client` 下管理 `venv` 和 `bin`。首次从 PyPI 安装最新兼容稳定版。再次运行时调用该环境的 `python -I -m qmt_rpyc.cli.client update`。脚本在检查依赖和 CLI 版本后注册入口，保留原有 `client.toml`。

用户 PATH 只加入含 `qmt-rpyc-client` 的 `bin`。Bash 和 Zsh 在当前终端中执行下载的脚本，使命令立即可用。脚本同时为 Zsh 的 `.zshrc`，或 Bash 的 `.bashrc` 和登录配置文件添加可重复加载的 PATH 设置。Windows 写入当前用户 PATH，独立客户端优先于托管服务附带的同名命令。只有托管服务时，其自带客户端仍与服务共用版本，执行该入口的 `update` 也会升级服务。

独立环境避免将服务或应用项目一同升级。代价是额外的磁盘占用，且使用 `import qmt_rpyc` 的项目仍需在各自的依赖中声明 `qmt-rpyc`。独立客户端原地更新，服务端的 `rollback` 只管理服务环境。

## Windows 托管安装

[在线入口](https://github.com/realqiyan/qmt-rpyc/blob/master/install.ps1)从仓库 `master` 加载。首次安装、迁移和修复入口时，脚本与 `update` 一样使用 `python -m pip download` 从 PyPI 官方索引选择最新兼容稳定版。pip 可以复用本地缓存，并[校验索引提供的 SHA-256](https://pip.pypa.io/en/stable/topics/secure-installs/#using-hashes-from-pypi-or-other-index-servers)。脚本只接受一个支持托管安装的正式版 wheel。

脚本为这次 `pip download` 设置 120 秒总时限，包含查询索引、下载和重试。等待期间每 10 秒显示一次已用时间。超时或校验失败时，脚本清理临时文件并退出，保留旧安装。下载成功后，管理器与服务端使用同一份 wheel，分别安装到各自的 Python 环境。首次安装且没有 `config.env` 时，脚本在临时目录中执行 `init`，避免导入调用目录下无关的 `.env`。

已存在 `installation.json` 时，脚本从固定入口调用本机 `update`。缺少启动脚本或管理器解释器时先用正式包修复入口。没有安装记录时，脚本依次查找旧托管 venv、PATH 中的 `qmt-rpyc-server.exe` 和当前用户默认 Python 安装目录，最后一种情况有多个候选时由用户选择。找到旧环境就调用 `--migrate`，没有找到则首次安装。

在线脚本在确认服务端版本和配置路径后，把服务命令目录放到当前进程和用户 PATH 前面。如果装有独立客户端，其命令目录排在服务命令目录之前。脚本保留其他路径和原有变量引用，重复执行会去重。系统 PATH 和 PowerShell 配置文件保持不变。手动执行 ZIP 中的批处理不会设置 PATH。

也可手动解压 [Windows ZIP](https://github.com/realqiyan/qmt-rpyc/releases/latest)，在 PowerShell 中执行 `.\install-server.bat`。批处理使用发行包内唯一且与固定版本匹配的 wheel。缺少 wheel 时从对应官方索引下载固定版本。安装后使用 `& "$env:LOCALAPPDATA\qmt-rpyc\bin\qmt-rpyc-server.cmd" status` 查询状态。

两种安装方式都使用当前用户的 `%LOCALAPPDATA%\qmt-rpyc` 目录。

| 路径 | 职责 |
|---|---|
| `bin\qmt-rpyc-server.cmd`、`bin\qmt-rpyc-client.cmd` | 固定入口，同步转发参数和退出码 |
| `manager` | 独立管理环境，负责 `update`、`rollback` 和托管卸载。其他命令在选中的环境执行 |
| `installation.json` | 同时保存当前版本、上一版及选中的配置文件路径。配置内容和认证密钥留在原处 |
| `releases\<随机标识>` | 每次安装使用独立目录，直接在最终路径创建 venv，保留入口脚本的绝对路径 |
| `state\<环境标识>` | 管理锁、实例锁、本机控制元数据和服务日志 |
| `config.env`、`data.sqlite3` | 默认配置和缓存，独立于版本目录 |

`install-server.bat --migrate` 接受旧服务端 exe 或 Python 解释器路径，省略时使用旧版托管 `venv`。管理器探测旧解释器的 `sys.prefix` 和发行版本，用该路径定位旧服务。即使版本相同也建立独立安装。旧环境作为首次回退目标，后续清理跳过外部环境。迁移后使用 `bin` 入口，旧的全局命令仍指向原 Python。旧前台版本缺少本机控制时需先手动退出。

安装、迁移和修复入口时会安装管理器。手动修复可执行 `install-server.bat --repair-manager`，修复前应先结束其他管理命令。日常更新保留管理器，因而可以切换到缺少新版升级命令的服务版本。

## 切换与回退

1. 按管理器、当前环境、上一环境的顺序取得非阻塞命令锁。若上一环境仍在运行，拒绝切换。显式 `--config` 优先，其次为运行中服务的配置、上次切换保存的路径和默认路径。
2. `update` 默认选择 PyPI 最新兼容稳定版。`--pre` 选择 TestPyPI，`--version` 按精确版本决定来源并允许指定降级。第三方依赖从 PyPI 获取。没有版本变化或默认目标较旧时返回 `unchanged`，服务继续运行。
3. 在新环境安装带 server 依赖的 wheel，执行 `pip check`。`rollback` 直接使用本地上一环境，外部共享环境只验证本项目。两条路径都在新进程检查包元数据、导入版本、适用的契约与桥协议编号以及两端 CLI 的帮助和版本。检查不依赖业务 RPC、QMT 连接或可用监听端口。
4. 备份已有配置。若服务正在运行，经独立控制通道排空并等待退出。在旧实例锁保护下，以同目录文件替换一次性发布当前和上一版本。回退交换两个引用，成功返回 `rolled_back`。切换后保留配置、缓存和已部署的 QMT 策略。
5. 成功后清理更早的托管版本，清理失败单独报告。按结果中的 `next_steps` 检查和启动。跨 MINOR 版本时须配套处理客户端和 BigQMT 策略。

| 失败位置 | 结果与处理 |
|---|---|
| 取得命令锁 | 直接报告锁路径和可用的操作名、PID。等占锁操作结束再试 |
| 下载、安装、验证、备份 | 保留原选择，旧服务可继续工作。检查终端中的具体错误 |
| 排空 | 排空超时恢复接收。若已开始退出但清理超时，使用 `status` 查看实际状态 |
| 停服后发布失败 | 原选择仍有效。检查 `--version`、`status` 后可手动 `start` |
| 发布后新服务启动失败 | 从固定入口执行 `rollback`，检查配套策略再启动。回退只切换软件环境 |

直接中断可能留下未选中的版本目录。管理命令以原子发布的文件为准。回退不撤销数据写入，也不重放业务请求。

## 本机控制与普通安装

`qmt_rpyc.processes` 以规范化的 Python 环境路径生成状态目录。`instance.lock` 覆盖服务生命周期，`command.lock` 仅用于互斥管理操作。操作系统锁决定归属，`command.owner` 只提供诊断信息。服务通过 loopback 上带随机凭据的有限 JSON 通道接受控制。控制元数据可能包含敏感配置，留在本机。

`start` 默认后台启动并确认 RPC 就绪，`--foreground` 供调试。`restart` 沿用运行中服务的配置和非敏感覆盖项。`stop` 默认等待请求、回复和下载 60 秒，排空超时重新开放接收。排空完成后由服务关闭连接，已关闭套接字上的轮询视为连接结束。`status` 单独报告进程和 RPC 状态，并在可用时查询业务健康信息。

普通服务端可在选定的 Python 环境中执行 `python -m pip install "qmt-rpyc[server]"`。普通环境的两个 `update` 入口共用安装流程。Windows 使用同一解释器的 `python -m qmt_rpyc.cli.server update` 或 `python -m qmt_rpyc.cli.client update`，直接调用 exe 会输出可复制的 PowerShell 命令。先下载 wheel 和依赖，再协调本环境服务停机、离线安装和验证。安装失败时按输出修复，普通环境没有托管回退。客户端应用重新启动后加载新版本。
