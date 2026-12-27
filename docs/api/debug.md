# BigQMT 调试入口

用于调查实际部署的完整 QMT（BigQMT）策略接口、参数、原始返回数据以及桥接传输/缓存状态。它独立于 24 个稳定业务操作，不进入业务契约指纹，也不承诺源方法或返回类型稳定。Python 和 CLI 调试连接只做现有 socket 认证，不进行业务契约协商，所以业务模型不匹配时也能调查服务端。

## 开启

在 Windows 服务端实际使用的 `config.env`（或进程环境变量）中设置：

```dotenv
QMT_RPYC_DEBUG=1
```

重启 `qmt-rpyc-server start` 后生效，启动信息会显示 `SDK debug: on`。
默认关闭；关闭时即使认证成功也返回 `DEBUG_DISABLED / not_executed`。
调试沿用共享密钥和 TLS 配置，权限与该实例的受信任管理员相同。
需搭配当前发行版本生成的策略文件，兼容规则见[版本规则](../versioning.md)。

## CLI

```bash
# 查看可描述的方法、白名单与桥接诊断目标
qmt-rpyc-client debug --profile office describe
qmt-rpyc-client debug --profile office describe context.get_option_detail_data

# 调用白名单只读原生方法（原样传递 JSON 位置参数与关键字参数）
qmt-rpyc-client debug --profile office call context.get_full_tick \
  --args '[["510050.SH"]]'
qmt-rpyc-client debug --profile office call context.get_instrumentdetail \
  --args '["510050.SH"]'

# 查询桥接传输与期权发现缓存诊断
qmt-rpyc-client debug --profile office call bridge.transport
qmt-rpyc-client debug --profile office call bridge.cache_info
qmt-rpyc-client debug --profile office call bridge.cache_stats
qmt-rpyc-client debug --profile office call bridge.clear_cache
```

选项如 `--profile`、`--timeout` 放在 `debug` 后、`call/describe` 前。

## Python

```python
from qmt_rpyc.client.debug import DebugClient, DebugError

with DebugClient.connect_profile("office") as client:
    print(client.describe("context.get_full_tick"))
    result = client.call(
        "context.get_instrumentdetail",
        args=["510050.SH"],
    )
    print(result)  # 原始策略字段名，无业务模型投影
    print(client.call("bridge.transport"))
```

也可调用 `DebugClient.connect(host, port, auth_key=..., timeout=...)`。
`DebugError.error` 保留类型、消息、阶段及执行结果是否未知。

## 持久缓存统计

启用共享密钥认证和 Debug 后，调用 `bridge.cache_stats` 可以查看本次服务运行期间的累计统计。此查询在 Windows 服务端本地完成，不调用 QMT。它不接受参数，不包含证券代码、请求内容、账户、数据库路径或错误原文。统计随服务重启清零，`bridge.clear_cache` 只清理期权发现缓存。

| 字段 | 含义 |
|---|---|
| `datasets.*.requests`、`request_time_ms` | 对外业务请求次数、累计处理毫秒数，含依赖和锁等待。批量请求计一次。 |
| `hits`、`partial_hits`、`misses`、`hit_rate` | 完全命中、部分命中、未命中及完全命中占全部查找的比例。尚无查找时比例为 null。日 K 和财报按证券计，资料按批次计，内部依赖也计查找。 |
| `source_calls`、`source_time_ms` | 实际回源尝试次数与累计毫秒数，含失败。计量单位是服务端的数据读取，底层可能拆成多个管道请求。并发或嵌套读取的耗时可以重叠。 |
| `source_reasons` | 按调用原因计数。包括缺失 `missing`、过期 `expired`、覆盖不足 `coverage`、强制刷新 `refresh`、实时部分 `live`、整窗或补齐回退 `fallback`、读取失败 `read_error` 和无法验证 `unverified`。 |
| `duplicate_rows` | 仅对日 K 计数。单证券查询中，回源得到的真实未复权行与本次已读的有效缓存行或此前回源行逐字段相同时计一次。 |
| `sqlite` | 查统计时才读取文件大小和各业务表行数。主文件与 WAL 字节数包含全部来源，行数仅限当前来源。尚未初始化或不可读取时返回 `available=false`。 |

## 目标范围与表示边界

- 目标名称使用 `context.<NAME>`、`global.<NAME>` 或 `bridge.<NAME>`。
- 策略侧只允许白名单中的只读方法，不开放交易、下载或任意代码执行；`describe` 会返回 `call_allowed`，能描述的方法不一定允许调用。
- `bridge.transport`、`bridge.cache_info`、`bridge.clear_cache` 接受空参数，用于连接诊断与期权发现缓存管理。桥接实例的心跳与连接状态通过 `system.get_health` 查询。
- 原样传递 JSON 位置参数和关键字参数，不绑定业务请求模型，不做期权名称补充、字段筛选、单位转换或批量错误包装。
- 返回值保持可 JSON 传输的原生表示：DataFrame 转为 `{"type": "DataFrame", "columns": ..., "index": ..., "data": ...}`，非字符串键映射转为 `{"type": "mapping", "items": [...]}`，numpy 标量转为 Python 标量，NaN 转为 `null`。
- 不支持远程函数回调、原生对象参数、pickle 或任意 Python 执行。
- 执行后的异常、响应无法解析或连接中断均保守报告 `unknown`，从不自动重试；执行前拒绝为 `not_executed`。
