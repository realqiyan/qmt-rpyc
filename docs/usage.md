# 常用查询示例

先完成[连接检查](../README.md#检查连接)。以下示例只读取数据，Python 代码均可独立运行，默认使用与命令行相同的连接配置。

## 查找接口

想知道某个接口要传哪些参数、返回什么字段，可在本地查询已安装的契约。以下命令无需连接服务。

```sh
qmt-rpyc-client api list market
qmt-rpyc-client api describe market.get_daily_bars
```

要确认目标服务支持哪些操作，运行 `qmt-rpyc-client call system.get_capabilities`。只读自检命令 `qmt-rpyc-client self-test` 会列出 `passed`、`failed` 和 `skipped`。缺少账户参数、能力不可用或时间预算用尽时会跳过相应检查。

## 处理批量行情

[首次查询](../README.md#查询行情)中的 `require_all()` 要求所有代码都成功，任一项失败就抛出 `BatchIncompleteError`。如果希望保留其余代码的报价，直接遍历 `items`，逐项检查状态。

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile() as client:
    result = client.market.get_ticks(["510050.SH", "600000.SH"])
    for item in result.items:
        if item.status == "ok":
            print(item.code, item.value.observed_at, item.value.last_price)
        else:
            print(item.code, item.error.error_type, item.error.message)
```

每次最多查询 500 个不同代码，结果按请求顺序返回。命令行也要检查每一项的 `status`，命令成功退出时仍可能有个别代码查询失败。

## 读取最近五根日 K

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile() as client:
    series = client.market.get_daily_bars(["510050.SH"], count=5).require_all()
    for bar in series["510050.SH"].rows:
        print(bar.trade_date, bar.close, bar.volume)
```

默认返回未复权日 K，按交易日从早到晚排列。要查固定区间，将 `count=5` 换成 `start` 和 `end`，在 Python 中使用 `datetime.date`。命令行可将下面的 JSON 保存为 UTF-8 文件 `bars.json`，再执行 `qmt-rpyc-client call --request bars.json`。

```json
{
  "operation": "market.get_daily_bars",
  "payload": {
    "codes": ["510050.SH"],
    "start": "2026-09-01",
    "end": "2026-09-18"
  }
}
```

若数据缺失，先确认完整 QMT 已有对应区间的数据。`refresh=True` 会重新向来源查询。BigQMT 的兼容下载任务即使返回 `completed`，也不能证明数据完整。复权和日期窗口规则见[持久数据读取](api/contract.md#持久数据读取)。

## 查询最近到期的期权链

先查标的当前可用的到期日。若有结果，选最近的一天，打印该日的合约数量和前五个代码。

```python
from qmt_rpyc import QmtClient

with QmtClient.connect_profile() as client:
    underlying = "510050.SH"
    expiries = client.options.get_expiry_dates(underlying)
    if expiries.dates:
        expiry = expiries.dates[0]
        chain = client.options.get_option_chain(underlying, expiry)
        print(expiry, len(chain.contract_codes), chain.contract_codes[:5])
    else:
        print("没有可用的到期日", expiries.market_date)
```

到期日包含当天。查询合约详情或行情时，保留返回代码原有的交易所后缀。当前期权链的范围和历史数据限制见 [API 公共约定](api/contract.md#公共约定)。

## 查询账户与委托

账户由每次请求的 `account` 参数指定。以下示例在终端中隐藏输入的账户号，只打印持仓和委托的条数。

```python
from getpass import getpass

from qmt_rpyc import QmtClient

account = getpass("请输入证券账户号 ")
with QmtClient.connect_profile() as client:
    positions = client.trading.list_positions(account)
    orders = client.trading.list_orders(account)
    print("持仓条数", len(positions), "委托条数", len(orders))
```

用 `qmt-rpyc-client api list trading` 浏览相关操作，用 `qmt-rpyc-client api describe trading.list_orders` 查看委托状态、成交数量等字段。

命令行下单和撤单需要 `--confirm-trading`。提交响应不代表成交，撤单响应也不代表最终撤销。遇到 `outcome="unknown"` 时应核对柜台委托记录，禁止自动重试。详见[委托定价](api/contract.md#委托定价)与[交易结果](api/contract.md#交易结果与参考字段)。
