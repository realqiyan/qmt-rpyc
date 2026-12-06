"""Shared synthetic BigQMT bridge and RPyC service fixtures for portable tests."""
from types import SimpleNamespace

import pytest


class _FakeFrame:
    """Lightweight DataFrame stub matching bridge_runtime.frame() duck typing."""

    def __init__(self, columns, index, rows):
        self.columns = list(columns)
        self.index = list(index)
        self._rows = [tuple(row) for row in rows]

    def itertuples(self, index=False, name=None):
        return iter(self._rows)


_FakeFrame.__name__ = "DataFrame"
_FakeFrame.__module__ = "pandas.core.frame"


def _make_tick(code):
    return {
        "time": 1789718400000,  # 2026-09-18 08:00:00 UTC
        "lastPrice": 10.5,
        "open": 10.2,
        "high": 10.6,
        "low": 10.1,
        "lastClose": 10.0,
        "amount": 105000.0,
        "settlementPrice": 0.0,
        "lastSettlementPrice": 0.0,
        "volume": 100,
        "pvolume": 10000,
        "stockStatus": 0,
        "openInt": 0,
        "askPrice": [10.51, 10.52, 10.53, 10.54, 10.55],
        "bidPrice": [10.49, 10.48, 10.47, 10.46, 10.45],
        "askVol": [10, 20, 30, 40, 50],
        "bidVol": [15, 25, 35, 45, 55],
    }


def _make_bar_frame(indices=("20260917", "20260918")):
    cols = (
        "open", "high", "low", "close", "volume", "amount",
        "settelementPrice", "openInterest", "preClose", "suspendFlag", "time",
    )
    rows = [
        (10.0, 10.5, 9.9, 10.2, 1000, 102000.0, 0.0, 0, 10.0, 0, 1789632000000 + i * 86400000)
        for i in range(len(indices))
    ]
    return _FakeFrame(cols, list(indices), rows)


class SyntheticQmtContext:
    """In-memory synthetic ContextInfo for StrategyRuntime."""

    def get_full_tick(self, selectors):
        if selectors == ["SH"]:
            return {"600000.SH": _make_tick("600000.SH")}
        if selectors == ["SZ"]:
            return {"000001.SZ": _make_tick("000001.SZ")}
        return {code: _make_tick(code) for code in selectors}

    def get_market_data_ex(self, fields, stock_code, period, start_time, end_time, count,
                           dividend_type, fill_data, subscribe):
        indices = ("20260917", "20260918")
        if count and count > 0:
            indices = indices[-count:]
        return {code: _make_bar_frame(indices) for code in stock_code}

    def get_trading_dates(self, code, start, end, count, period):
        dates = ["20260917", "20260918"]
        if start:
            dates = [d for d in dates if d >= start]
        if end:
            dates = [d for d in dates if d <= end]
        if count and count > 0:
            dates = dates[-count:]
        return dates

    def get_instrumentdetail(self, code):
        parts = code.split(".")
        return {
            "InstrumentID": parts[0],
            "ExchangeID": parts[1] if len(parts) > 1 else "SH",
            "InstrumentName": "TestStock",
            "CreateDate": 0,
            "OpenDate": 20200102,
            "ExpireDate": 0,
            "FloatVolume": 1000.0,
            "TotalVolume": 2000.0,
            "VolumeMultiple": 1,
            "IsTrading": True,
            "PreClose": 10.0,
            "SettlementPrice": 0.0,
            "UpStopPrice": 11.0,
            "DownStopPrice": 9.0,
            "PriceTick": 0.01,
        }

    def get_option_detail_data(self, code):
        if not code.endswith((".SHO", ".SZO")) and not code.startswith("1000"):
            return {}
        parts = code.split(".")
        return {
            "InstrumentID": parts[0],
            "ExchangeID": parts[1] if len(parts) > 1 else "SHO",
            "InstrumentName": "TestOption",
            "OptUndlCode": "510050",
            "OptUndlMarket": "SH",
            "optType": "CALL",
            "ExpireDate": 20260923,
            "EndDelivDate": 20260923,
            "OptExercisePrice": 3.0,
            "OptUnit": 10000,
            "UpStopPrice": 0.5,
        }

    def get_option_undl_data(self, underlying):
        if underlying == "":
            return {"510050.SH": ["10000001.SHO"]}
        if underlying == "510050.SH":
            return ["10000001.SHO"]
        return []

    def get_sector(self, index):
        return ["600000.SH"]

    def get_weight_in_index(self, index, code):
        return 0.5

    def get_divid_factors(self, code):
        return {1782748800000: [0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.99]}

    def get_raw_financial_data(self, fields, codes, start, end, date_basis):
        code = codes[0]
        report = 1782748800000
        announced = 1786723200000
        return {
            code: {
                field: {
                    report: float(report) if field.endswith(".m_timetag")
                    else float(announced) if field.endswith(".m_anntime")
                    else 100.0
                }
                for field in fields
            }
        }


def make_trading_api(account_id="ACC1"):
    orders = []
    counter = [0]
    account_row = {
        "m_strAccountID": account_id,
        "m_nBrokerType": 2,
        "m_dAvailable": 100000.0,
        "m_dFrozenCash": 0.0,
        "m_dStockValue": 50000.0,
        "m_dBalance": 150000.0,
    }
    position_row = {
        "m_strAccountID": account_id,
        "m_strInstrumentID": "600000",
        "m_strExchangeID": "SH",
        "m_nVolume": 1000,
        "m_nCanUseVolume": 1000,
        "m_nFrozenVolume": 0,
        "m_nOnRoadVolume": 0,
        "m_nYesterdayVolume": 1000,
        "m_dOpenPrice": 10.0,
        "m_dMarketValue": 10500.0,
    }

    def get_trade_detail_data(account, account_type, kind):
        if account != account_id or account_type != "STOCK":
            return []
        if kind == "ACCOUNT":
            return [dict(account_row)]
        if kind == "POSITION":
            return [dict(position_row)]
        if kind == "ORDER":
            return [dict(row) for row in orders]
        return []

    def passorder(op_type, order_type, account, code, price_type, price, volume, strategy_name, quick_trade, remark, ctx):
        counter[0] += 1
        ref = f"{counter[0]:05d}"
        inst, exch = code.split(".")
        orders.append({
            "m_strAccountID": account,
            "m_strInstrumentID": inst,
            "m_strExchangeID": exch,
            "m_strOrderRef": ref,
            "m_strOrderSysID": ref,
            "m_strInsertDate": "20260918",
            "m_strInsertTime": "100000",
            "m_nOpType": op_type,
            "m_nOrderPriceType": price_type,
            "m_dLimitPrice": float(price),
            "m_nVolumeTotalOriginal": volume,
            "m_nVolumeTraded": 0,
            "m_dTradedPrice": 0.0,
            "m_nOrderStatus": 50,
            "m_strErrorMsg": "",
            "m_strSource": strategy_name,
            "m_strRemark": remark,
        })
        return 0

    def can_cancel_order(sysid, account, account_type):
        return any(row["m_strOrderSysID"] == sysid and row["m_strAccountID"] == account for row in orders)

    def get_value_by_order_id(sysid, account, account_type, kind):
        for row in orders:
            if row["m_strOrderSysID"] == sysid and row["m_strAccountID"] == account:
                return dict(row)
        return None

    def cancel(sysid, account, account_type, ctx):
        for row in orders:
            if row["m_strOrderSysID"] == sysid and row["m_strAccountID"] == account:
                row["m_nOrderStatus"] = 54
                return True
        return False

    api = {
        "get_trade_detail_data": get_trade_detail_data,
        "passorder": passorder,
        "can_cancel_order": can_cancel_order,
        "get_value_by_order_id": get_value_by_order_id,
        "cancel": cancel,
    }
    return api, orders


@pytest.fixture
def service():
    from qmt_rpyc.adapters.bigqmt.bridge_queue import BridgeQueue
    from qmt_rpyc.adapters.bigqmt.bridge_runtime import StrategyRuntime
    from qmt_rpyc.adapters.bigqmt.connection import ConnectionManager
    from qmt_rpyc.adapters.bigqmt.factory import create_providers
    from qmt_rpyc.adapters.bigqmt.transport import PipeTransport
    from qmt_rpyc.server.dispatch import Dispatcher
    from qmt_rpyc.server.downloads import DownloadTaskManager
    from qmt_rpyc.server.service import XtquantService

    import threading
    context = SyntheticQmtContext()
    api, orders = make_trading_api("ACC1")
    runtime = StrategyRuntime(context, api)
    bridge = BridgeQueue(runtime)
    pump_lock = threading.Lock()

    def exchange(name, raw, deadline):
        with pump_lock:
            runtime.owner_thread = threading.get_ident()
            ticket = bridge.submit(raw)
            bridge.pump()
            return ticket.poll()

    transport = PipeTransport(exchange_fn=exchange)
    cm = ConnectionManager(account_id="ACC1", transport=transport)
    cm.probe()
    dm = DownloadTaskManager(max_workers=1)

    XtquantService._debug_handler = None
    XtquantService._require_auth = False
    XtquantService._connection_mgr = cm
    XtquantService._download_mgr = dm
    XtquantService._request_gate = None
    providers = create_providers(cm)
    providers.trading.observation_seconds = 0.05
    providers.trading.sleep = lambda _t: None
    XtquantService._dispatcher = Dispatcher(
        providers, dm, cm.get_health_status, lambda: XtquantService._active_clients
    )

    svc = XtquantService()
    svc._synthetic_context = context
    svc._synthetic_api = api
    svc._synthetic_orders = orders
    svc._synthetic_runtime = runtime
    yield svc

    cm.stop()
    dm.shutdown()
