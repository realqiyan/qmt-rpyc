# 类型化 QMT 桥接架构

qmt-rpyc 让客户端通过稳定的业务接口访问完整 QMT（BigQMT）。客户端只需安装 Python 包。Windows 服务端负责网络通信、请求校验和数据缓存，QMT 内置策略负责在终端内调用原生接口。

## 一次行情查询的执行路径

以 [README 的行情示例](../../README.md#查询行情)为例，跟踪 `510050.SH` 的最新报价如何从 QMT 返回客户端。下列源码路径均相对于 [src/qmt_rpyc](https://github.com/realqiyan/qmt-rpyc/tree/master/src/qmt_rpyc)。

1. **建立连接。** 客户端完成认证和[契约协商](#契约与协商)。[operations.py](https://github.com/realqiyan/qmt-rpyc/blob/master/src/qmt_rpyc/contracts/operations.py) 定义了 `market.get_ticks` 的请求和返回类型。客户端与服务端用同一套定义校验数据。
2. **发送请求。** `client/market.py` 将代码列表封装成 `CodesRequest`。命令行从 JSON 构造相同的请求。`transport/messages.py` 校验参数、生成请求 ID，通过 RPyC 发送 JSON。
3. **选择数据来源。** `server/dispatch.py` 检查操作和可用能力，再调用行情接口。`storage/providers.py` 将快照查询直接交给 BigQMT 适配器。换成历史日 K 查询时，这一步会先检查[持久缓存](persistent-cache.md#查询与刷新)。
4. **在 QMT 中取价。** `adapters/bigqmt/reader.py` 通过同机命名管道发送 `ticks` 请求。策略的定时回调处理队列，`adapters/bigqmt/bridge_runtime.py` 在策略线程调用 `get_full_tick`。
5. **返回结果。** `adapters/bigqmt/market.py` 把来源字段 `time` 和 `lastPrice` 转成 `Tick.observed_at` 和 `Tick.last_price`。服务端校验批量结果，客户端核对请求 ID 和结果模型。Python 调用方得到 `BatchResult`，命令行将其输出为 JSON。

字段和调用行为见 [API 文档](../api/contract.md)，兼容编号与发行版本见[版本规则](../versioning.md)。

## 模块与依赖

| 模块 | 职责 |
|---|---|
| `contracts/` | 按业务组织冻结的请求与结果；操作注册、描述生成和边界校验 |
| `client/` | `QmtClient` 能力入口、连接、自检与下载句柄 |
| `transport/` | HMAC 认证、RPyC/TLS 连接、严格 JSON 编解码及消息关联 |
| `server/` | 固定操作调度、下载任务、健康状态、配置与进程生命周期 |
| `adapters/` | 适配器接口与注册表；`bigqmt/` 负责策略生成、管道传输、来源转换与连接生命周期 |
| `storage/` | 查询驱动的业务持久缓存、覆盖证据及本地派生 |
| `cli/` | 本机配置、管理、诊断与公共操作调用 |

`contracts` 不依赖传输、客户端、服务端或适配器；客户端与传输不导入服务端及适配器。服务端通过 `adapters/interfaces.py` 的 Providers 访问业务能力，启动入口负责装配具体实现。适配器直接返回公共模型，可使用 codec 校验模型，不能依赖 RPyC 连接。`__init__.py` 只导出符号；模型导入不加载网络或适配器。

采用单一发行包和按业务组织的请求/结果模型，避免每个操作一个包及提前拆分多个发行包。策略环境的原生接口只用于只读调试，不投射为公共 API；这样后续扩展新适配器时使用方仍依赖同一业务语义。

## 契约与协商

客户端认证后调用 `negotiate(contract_hash)`，服务端返回契约版本、指纹和各操作的 `Capability`。指纹涵盖模型字段、默认值、操作集合与行为修订；不匹配立即拒绝。

稳定业务 RPC 为 `call(payload_json)`。请求携带 `contract_version`、`request_id`、`operation` 和 `payload`；响应保留关联字段，成功返回 `data`，失败返回 `OperationError`（含排空阶段的 `SERVER_DRAINING`）。客户端验证消息关联与返回模型。RPC 只传 JSON 字符串，禁用 pickle 和通用 public attribute 访问；当前不提供 HTTP 服务。

codec 拒绝多余字段、缺失必需字段、无效联合判别、重复 JSON 键、bool 充当数字和非有限浮点。日期、时间、身份、批量及字段约定统一见 [API 公共约定](../api/contract.md#公共约定)。来源标识与数值口径由适配器保留，不凭样本全局改写后缀、换算单位或替应用四舍五入。数值时间戳在适配器中转换，服务及诊断入口不全局替换标准库 `datetime`。

解码与内存校验共用基本类型规则和可空联合类型的分派。日期和时刻仍分别接收线上字符串和内存对象。编译缓存保留声明对象及其泛型绑定的身份。Python 会将成员相同、次序不同的联合类型视为相等，直接按相等性缓存会让先前的声明决定后续匹配顺序、数值类型和错误顺序。缓存有容量上限，条目持有原声明的引用。

## 批量、错误与副作用

批量按请求顺序返回逐项结果，保留有界线程并发（最多 500 个去重标的）。`adapters/batch.py` 统一完成模型校验和逐项错误转换；连接及能力错误上抛，单条缺失或非法结果不会变成零值、空成功或破坏其他证券的结果。对大批量日 K 与证券资料请求，BigQMT 适配器按批分片以控制在 16 MiB 管道响应帧上限内。

有副作用的请求在无法确定执行结果时报告 `unknown`，不能解释为拒绝，也不自动重试。服务端排空期间明确拒单并返回 `SERVER_DRAINING`（`phase="pre_execution", outcome="not_executed"`）。下载句柄只查询任务，不重放创建请求；等待超时不取消或重提任务。任务标识不跨服务重启持久化，已淘汰任务报 `TASK_NOT_FOUND`，来源没有进度时返回 `None`。

## 启动、安全与验收

RPC 先启动，BigQMT 管道首次探测及心跳重连在后台执行，使 QMT 维护或策略未启动不妨碍认证、协商、健康查询和离线持久缓存读取。

每个监听器通过 `build_service` 创建专属 RPyC 服务类。该类共享本实例的分派器、排空控制、调试开关和连接计数，每条连接单独保存认证及协商结果。认证失败限流也由监听器持有。启动中途失败和正常退出都按监听器、下载任务、缓存连接池、桥接连接的顺序清理已创建的资源，单项清理报错仍继续释放其余资源。

进程入口仅在本次运行期间持有轮转日志、控制台输出和崩溃文件。退出或启动失败时移除本次安装的处理器并恢复日志级别。宿主已有的崩溃处理器沿用其原有输出。CLI 与服务端使用同一个账户遮蔽规则。

认证配置无效和端口占用是启动错误。历史数据在覆盖与时效满足时可离线读取，具体规则见[持久缓存设计](persistent-cache.md)。

后台心跳按 `QMT_HEARTBEAT_INTERVAL` 探测管道健康；当传输层检测到链路/实例失效时立即唤醒重连线程，而单次业务请求超时仅关闭该句柄，不注销全局连接实例。`qmt-rpyc-server check` 同步验证实际管道连接。

每个实例服务一个人的 QMT 和账户环境。共享认证密钥持有者对该实例拥有完整信任；部署面向受信任内网，不提供多租户授权。HMAC 不加密，TLS/mTLS 可选，TLS 握手在每连接工作线程内带超时执行，单连接握手失败不影响监听循环。服务端配置由 `server/config.py` 管理。启动、检查、状态查询和桥接脚本生成按默认值、所选文件、已保存的启动覆盖项（如有）、当前环境变量的次序取值。配置文件统一按 UTF-8 读取，允许字节序标记。服务端解析配置文件需要安装 server 依赖，缺失时拒绝把变量表达式当作实际配置。Windows 环境键按大写匹配，大小写不同且值冲突时拒绝启动。变量展开遵循相同的当前环境、已保存覆盖项、文件值优先顺序。读取文件只产生本次调用的配置快照，启动失败和切换文件均不会把配置写回进程环境。批量并发度随启动配置一起解析。旧 `config.env` 中的历史键仍可保留。进程管理及升级见[本机软件升级](software-update.md)。

可移植测试使用合成 BigQMT 桥接和本地 RPyC，Windows/QMT 行为须在实际部署验证，mock 通过不能替代实机验收。部署清单、账户信息及逐次验收日志不入仓库。

## 显式开启的调试入口

`debug(payload_json)` 沿用认证，仅在 `QMT_RPYC_DEBUG=1` 时启用。独立 `DebugClient` 无需业务协商，仅允许白名单内的只读策略方法及桥接诊断目标，不进入公共操作表或契约指纹。入口与限制见[调试接口](../api/debug.md)。

## 适配器注册与 BigQMT 策略桥

`adapters/registry.py` 保留适配器注册与 `QMT_RPYC_ADAPTER` 显式选择机制，为后续接入其他适配器留出扩展缝，默认且当前内置注册项为 `bigqmt`。未知标识拒绝启动，不运行中热切换。

项目自维护完整 QMT 策略桥，不依赖外部 `xtquant`、`numpy`、`pandas` 或 `psutil`。策略与外部服务通过 Windows 同机命名管道通信，远程仍使用 RPyC，避免额外中间件及策略环境网络依赖。管道实现保证重叠 I/O 异步读写、取消清理、断线恢复和未知结果不重发。策略生成文件使用 GBK 编码，兼容目标 Python 3.6；外部服务支持 64 位 Python 3.9+。

策略生成核心位于安装包的 `adapters/bigqmt/strategy.py`，读取同包桥接源码并生成独立文件。CLI `qmt generate` 与发布构建脚本共用该核心，避免两套模板漂移。CLI 使用服务端配置优先级选择管道名，发布脚本使用默认管道名。生成只需标准库，不连接 QMT 或 RPC，不写入认证密钥或账户。版本与确定性源码指纹随文件生成，修改管道名也会改变指纹。操作步骤见 [Windows 服务端](../../README.md#windows-服务端)。

BigQMT 的历史行情、财务及指数权重下载为兼容空实现：完整 QMT 自身负责数据获取，桥接仍创建独立任务并报告处理状态。`completed` 不表示发起了实际下载，不能用作刷新屏障或数据覆盖证据；capabilities 的 reason 与日志明确说明此差异。
