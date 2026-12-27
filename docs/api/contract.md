# 公共 API 与模型查询

第一次调用可以从[行情、日 K 和期权链示例](../usage.md)开始。公共操作、请求参数和返回类型以 `src/qmt_rpyc/contracts/operations.py` 为准。操作清单由契约生成，桥接调试入口独立于公共契约。客户端与服务端连接时会检查契约是否匹配，兼容范围见[版本规则](../versioning.md)。

## 按需查看接口

```sh
qmt-rpyc-client api list
qmt-rpyc-client api list options
qmt-rpyc-client api describe options.get_option_chain
qmt-rpyc-client api describe market.get_ticks --json
```

`list` 每行列名称与用途；`describe` 展示请求必填项、默认值、类型、枚举、
嵌套返回模型、字段含义及操作错误。`--json` 输出带说明的结构，`--compact` 输出单行 JSON。
这些命令不连接服务器，展示本机安装包的契约。运行时可用性通过 `system.get_capabilities` 查询。

需要原始契约及指纹时，在工程根目录运行：

```sh
python scripts/dump_contract.py --output /tmp/qmt-contract.json
```

导出文件是当前代码的派生物，不作为另一份手工维护的接口清单入库。

## 代码入口

以下为源码仓库路径。Windows 安装包用户可直接通过上述 CLI 查询已安装契约。

| 范围 | 权威定义 |
| --- | --- |
| 操作名称、请求/返回类型、有副作用标记、契约指纹 | `src/qmt_rpyc/contracts/operations.py` |
| 模型字段、默认值及校验 | `src/qmt_rpyc/contracts/{market,options,instruments,reference,financials,trading,downloads,system,common}.py` |
| API 用途、字段含义与单位说明 | `src/qmt_rpyc/contracts/documentation.py` |
| 递归类型描述 | `src/qmt_rpyc/contracts/schema.py` |
| 请求/响应对应关系校验 | `src/qmt_rpyc/contracts/validation.py` |
| JSON 编解码 | `src/qmt_rpyc/transport/codec.py` |

说明文案不进入契约指纹；字段、类型、默认参数及行为修订进入指纹。
公开操作和嵌套字段的说明完整性由测试约束。

## 公共约定

- 模型为冻结 dataclass；Python 序列为 tuple，JSON 中为数组。null 与空数组含义不同。
- 日期用 YYYY-MM-DD。时刻必须含时区，线协议统一 UTC。K 线查询和历史行情下载仅支持日 K，使用上海交易日标识。
- 财务查询及下载支持 Balance、Income、CashFlow、Capital、PershareIndex，默认全选五表。请求不支持的表时，执行前报 `INVALID_ARGUMENTS`。未请求的表为 null，已请求且源端确认无记录的表为空数组。
- 身份字段是不透明字符串；保留券商后缀，不能全局把 SHO/SZO 改为 SH/SZ。
- 批量最多 500 个不重复代码；结果逐项对应，失败不填零或静默丢弃。
- 当前到期日和期权链只服务未到期合约（含当天）；详情按给定代码查询，不伪造历史目录。
- 下载完成只表示源调用结束，不保证数据完整或最新；未知下单、撤单和任务创建结果不可自动重试。

内部装配及来源边界见[架构](../design/architecture.md)。
只读策略与桥接诊断通过[调试入口](debug.md)调查，不作为应用稳定接口。

## 委托定价

`trading.submit_order` 必须显式指定 `pricing`，不提供默认值或自动降级：

| pricing | QMT 报价类型 | price |
| --- | --- | --- |
| `LIMIT` | `FIX_PRICE=11` | 必须为有限且大于零的限价 |
| `LATEST_PRICE` | `LATEST_PRICE=5` | 有限非负参考价格原样传给 QMT；省略或 null 时传 0 |

Python 调用的 `pricing`、`price` 为关键字参数。限价不会被转换为最新价；
LATEST_PRICE 保留已有调用方的参考价格，参考价格不构成限价约束。
委托查询识别以上两种模式；未知源类型返回 `UNKNOWN`，原始价格类型可通过原生调试接口核查。
QMT 声明类型不代表每个品种和账户均能使用；不自动替换券商拒绝的委托类型。


## 交易结果与参考字段

`TradingReference.source_is_trading` 与 `settlement_price` 允许 null，表示来源未提供；false 和 0 保留。BigQMT 资料中的前结算字段不以行情当日结算价替代，其余必需参考字段仍要求有效来源值。

`correlation_ref` 透传投资备注，不能用策略名替代订单关联标记。策略名由应用管理，适配器向 QMT 对应参数传空字符串。委托编号与柜台合同编号分别用于对应撤单方式；提交响应不表示成交，撤单 `succeeded` 也不表示最终已撤销。

旧版本字段与操作的迁移历史见[更新日志](https://github.com/realqiyan/qmt-rpyc/blob/master/CHANGELOG.md)，当前可用字段以本机 `api describe` 为准。

## 持久数据读取

日 K、交易日历、分红事件、财报、证券资料、期权条款、期权标的列表和到期日集合接受 `refresh=False`。true 时同步回源，日 K 查询会刷新所需的交易日历，复权查询还会刷新事件集合。失败不返回旧值，不触发源端下载或后台任务。

QMT 的市场交易日历和证券日 K 可能有不同的历史起点。日历范围外仍可能存在真实行情，空日历不能证明该区间没有交易。补齐时若日历遗漏了实际行情日期，普通查询采用 QMT 对完整窗口的结果，指定 `event_cutoff` 的查询仅在能验证补齐结果时才本地派生。

非 count 日 K 的缺省 start 为结束日期前一年，结束日期缺省为上海当天；起点早于来源报告的上市日期时裁剪至上市日，上市日期未知时不推测。count 保留从 end 向前取指定数量的语义，与 start 互斥，不套用一年起点。

`event_cutoff` 使本地复权只使用不晚于指定日期的事件；默认 None 使用最新事件视图。设置 cutoff 后无法安全本地派生时该证券明确失败，不能用来源锚定最新的结果替代。普通请求无法安全派生时保持完整来源结果。

有效且已证的历史范围可离线读取，复权还需有效的事件依赖。含当天的日 K 始终回源。QMT 明确返回某市场的上海当天为交易日后，当前服务进程可在当日有效期内复用该结论。空响应不会被记作休市。历史部分仍需独立满足覆盖和时效要求。

BigQMT 按证券读取完整分红事件集合。查询分红和计算复权共用这份集合，返回的事件仍限于请求范围。对任一区间指定 `refresh=True` 会同步更新该证券的完整事件集合，复权截止日仍按每次请求单独应用。

查询期权到期日或合约链时，服务端复用已验证的合约条款。需要重新发现合约时，当前成员以 QMT 返回的代码清单为准。要立即核对该标的的完整清单与条款，可调用 `options.get_expiry_dates(underlying, refresh=True)`。单独刷新一组详情只能更新这些合约，不能证明整个期权链完整。

各适配器的覆盖限制、相关股改与 front 窗口例外、count 后缀复用条件见[持久缓存设计](../design/persistent-cache.md)。响应成功和下载 completed 均不证明数据已完整缓存。
