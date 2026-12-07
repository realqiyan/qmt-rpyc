"""Property-based regressions for BigQMT trading timestamps, positions/orders, and option ticks (Q7)."""
from datetime import date, datetime, time as dt_time, timedelta, timezone
import random
from types import SimpleNamespace

import pytest

from qmt_rpyc.adapters.bigqmt.bridge_runtime import ARGUMENTS, BAR_FIELDS, StrategyRuntime
from qmt_rpyc.adapters.bigqmt.reader import StrategyReader
from qmt_rpyc.adapters.bigqmt.trading import TradingAdapter, _parse_order_timestamp
from qmt_rpyc.contracts.trading import AccountRequest, OrdersRequest
from qmt_rpyc.storage.policy import SHANGHAI

UTC = timezone.utc


class _FakeDataFrame:
    def __init__(self, data=(), columns=(), index=()):
        self.columns = list(columns)
        self.index = list(index)
        self._rows = [tuple(row) for row in data]

    def itertuples(self, index=False, name=None):
        return iter(self._rows)


_FakeDataFrame.__name__ = "DataFrame"
_FakeDataFrame.__module__ = "pandas.core.frame"



# ===========================================================================
# Cluster Q7 (03d7a6c, 7bd90fe, f653d66): Trading & Option tick/discovery
# ===========================================================================


def test_q7_parse_order_timestamp_random_valid_and_invalid_inputs():
    """Commits 7bd90fe, f653d66: 200 random valid YYYYMMDD + 0..6-digit HHMMSS & 100 invalid cases."""
    rng = random.Random(70701)

    # 200 randomized valid timestamps including 0..6 digit times, int inputs, and padding whitespace.
    base_ord = date(2000, 1, 1).toordinal()
    max_ord = date(2035, 12, 31).toordinal()
    for trial in range(200):
        d = date.fromordinal(rng.randint(base_ord, max_ord))
        date_str = d.strftime("%Y%m%d")
        if trial < 10:
            # Explicit boundary: empty, None, "0", 0 -> 00:00:00
            raw_time = rng.choice(["", None, "0", 0, "  0  "])
            hh, mm, ss = 0, 0, 0
        else:
            # Cover 1..6 digits (e.g., 5 -> 00:00:05, 93005 -> 09:30:05, 150000 -> 15:00:00)
            width = rng.randint(1, 6)
            if width <= 2:
                hh, mm, ss = 0, 0, rng.randint(0, 59)
            elif width <= 4:
                hh, mm, ss = 0, rng.randint(0, 59), rng.randint(0, 59)
            else:
                hh, mm, ss = rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59)
            raw_int = hh * 10000 + mm * 100 + ss
            raw_time = rng.choice([str(raw_int), f"{raw_int:06d}", raw_int, f" {raw_int} "])

        raw_date = rng.choice([date_str, int(date_str), f" {date_str} "])
        parsed = _parse_order_timestamp(raw_date, raw_time)
        assert parsed == datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=SHANGHAI)
        assert parsed.tzinfo == SHANGHAI

    # 100 randomized invalid dates & times must ALWAYS raise ValueError.
    invalid_cases = [
        ("20250229", "093000"),  # non-leap Feb 29
        ("20261301", "093000"),  # month 13
        ("20260010", "093000"),  # month 00
        ("20260431", "093000"),  # April 31
        ("20260501", "240000"),  # hour 24
        ("20260501", "126000"),  # minute 60
        ("20260501", "120060"),  # second 60
        ("", "093000"),
        ("abcdefgh", "093000"),
        ("20260501", "1234567"),
        ("20260501", "12ab34"),
    ]
    while len(invalid_cases) < 100:
        kind = rng.choice(["bad_month", "bad_day", "bad_hour", "bad_min", "bad_sec", "garbage"])
        y = rng.randint(2000, 2030)
        if kind == "bad_month":
            invalid_cases.append((f"{y:04d}{rng.randint(13, 99):02d}01", "093000"))
        elif kind == "bad_day":
            invalid_cases.append((f"{y:04d}01{rng.randint(32, 99):02d}", "093000"))
        elif kind == "bad_hour":
            invalid_cases.append((f"{y:04d}0510", f"{rng.randint(24, 99):02d}0000"))
        elif kind == "bad_min":
            invalid_cases.append((f"{y:04d}0510", f"10{rng.randint(60, 99):02d}00"))
        elif kind == "bad_sec":
            invalid_cases.append((f"{y:04d}0510", f"1010{rng.randint(60, 99):02d}"))
        else:
            invalid_cases.append((f"{y:04d}0510", f"{rng.randint(1000000, 9999999)}"))

    for bad_date, bad_time in invalid_cases:
        with pytest.raises(ValueError):
            _parse_order_timestamp(bad_date, bad_time)


def test_q7_list_positions_and_list_orders_uniqueness_dedup_and_sorting():
    """Commits 7bd90fe, f653d66: list_positions rejects duplicates; list_orders sorts & dedups."""
    rng = random.Random(70702)

    # 1) 80 randomized trials for list_positions.
    for trial in range(80):
        n = rng.randint(0, 15)
        rows = []
        for i in range(n):
            exch = rng.choice(["SH", "SZ"])
            inst = f"{600000 + i:06d}"
            qty = rng.randint(100, 5000)
            avail = rng.randint(0, qty)
            rows.append({
                "m_strAccountID": "ACC1",
                "m_strInstrumentID": inst,
                "m_strExchangeID": exch,
                "m_nVolume": qty,
                "m_nCanUseVolume": avail,
                "m_dOpenPrice": round(rng.uniform(1.0, 50.0), 2),
                "m_dMarketValue": round(rng.uniform(100.0, 50000.0), 2),
            })
        rng.shuffle(rows)
        transport = SimpleNamespace(request=lambda cmd, args, timeout=None: {
            "ok": True,
            "data": {"account_type": "STOCK", "rows": rows},
        })
        positions = TradingAdapter(transport).list_positions(AccountRequest("ACC1"))
        assert len(positions) == n
        assert [p.instrument for p in positions] == sorted(p.instrument for p in positions)

        # Inject a duplicate instrument -> must raise ValueError.
        if n >= 1:
            dup_rows = list(rows) + [dict(rng.choice(rows))]
            rng.shuffle(dup_rows)
            dup_transport = SimpleNamespace(request=lambda cmd, args, timeout=None: {
                "ok": True,
                "data": {"account_type": "STOCK", "rows": dup_rows},
            })
            with pytest.raises(ValueError, match="duplicate position identity"):
                TradingAdapter(dup_transport).list_positions(AccountRequest("ACC1"))

    # 2) 100 randomized trials for list_orders.
    for trial in range(100):
        n = rng.randint(0, 15)
        rows = []
        expected_broker_wins = {}
        for i in range(n):
            ref = f"ORD-{trial}-{i:03d}"
            hh = rng.randint(9, 15)
            mm = rng.randint(0, 59)
            ss = rng.randint(0, 59)
            t_str = str(hh * 10000 + mm * 100 + ss)
            base_row = {
                "m_strAccountID": "ACC1",
                "m_strInstrumentID": f"{600000 + i:06d}",
                "m_strExchangeID": rng.choice(["SH", "SZ"]),
                "m_strOrderRef": ref,
                "m_strOrderSysID": f"SYS-{i}" if rng.random() < 0.7 else "",
                "m_strInsertDate": "20260928",
                "m_strInsertTime": t_str,
                "m_nOpType": rng.choice([23, 24]),
                "m_dLimitPrice": round(rng.uniform(5.0, 30.0), 2),
                "m_nVolumeTotalOriginal": 200,
                "m_nVolumeTraded": 0,
                "m_dTradedPrice": 0.0,
                "m_nOrderStatus": 50,
                "m_strErrorMsg": "",
                "m_strRemark": f"mk{i}",
            }
            rows.append(base_row)
            # Optionally add a paired local-signal/broker row sharing order_id -> broker must win.
            if rng.random() < 0.3:
                paired = dict(base_row)
                if base_row["m_strOrderSysID"]:
                    paired["m_strOrderSysID"] = ""
                    expected_broker_wins[ref] = base_row["m_strOrderSysID"]
                else:
                    paired["m_strOrderSysID"] = f"SYS-PAIR-{i}"
                    expected_broker_wins[ref] = paired["m_strOrderSysID"]
                rows.append(paired)

        rng.shuffle(rows)
        transport = SimpleNamespace(request=lambda cmd, args, timeout=None: {
            "ok": True,
            "data": {"account_type": "STOCK", "rows": rows},
        })
        orders = TradingAdapter(transport).list_orders(OrdersRequest("ACC1"))
        assert len(orders) == n
        assert len({o.order_id for o in orders}) == n
        sort_keys = [(o.submitted_at, o.order_id) for o in orders]
        assert sort_keys == sorted(sort_keys)
        by_id = {o.order_id: o for o in orders}
        for ref, expected_sys_id in expected_broker_wins.items():
            assert by_id[ref].exchange_order_id == expected_sys_id

        # Inject a true duplicate (both with sysid or both without sysid) -> must raise ValueError.
        if n >= 1:
            victim = dict(rng.choice(rows))
            dup_rows = [victim, dict(victim)]
            dup_transport = SimpleNamespace(request=lambda cmd, args, timeout=None: {
                "ok": True,
                "data": {"account_type": "STOCK", "rows": dup_rows},
            })
            with pytest.raises(ValueError, match="duplicate order reference"):
                TradingAdapter(dup_transport).list_orders(OrdersRequest("ACC1"))


def test_q7_option_tick_fallback_chunking_and_malformed_frame_isolation():
    """Commits 03d7a6c, 7bd90fe, f653d66: option tick fallback chunk<=16 & StrategyReader methods."""
    rng = random.Random(70703)

    # 1) 80 randomized trials of StrategyRuntime._ticks option fallback.
    for trial in range(80):
        n_codes = rng.randint(1, 55)
        selectors = []
        for i in range(n_codes):
            suffix = rng.choice(["SH", "SZ", "SHO", "SZO"])
            selectors.append(f"{10000000 + trial * 100 + i:08d}.{suffix}")

        direct_ticks = {}
        for code in selectors:
            if rng.random() < 0.45:
                direct_ticks[code] = {"lastPrice": round(rng.uniform(0.1, 20.0), 4), "time": 1790524800000}

        expected_missing_opts = [
            c for c in selectors if c.endswith((".SHO", ".SZO")) and c not in direct_ticks
        ]

        # Decide per-option fallback behavior and optional chunk-level exception.
        opt_plan = {
            c: rng.choice(["valid", "valid", "valid", "empty", "multi_row", "dup_col", "non_df", "omitted"])
            for c in expected_missing_opts
        }
        failing_chunk_idx = rng.randint(0, 3) if rng.random() < 0.25 else -1
        fallback_chunks = []

        def fake_market_data_ex(**kwargs):
            chunk = list(kwargs["stock_code"])
            chunk_idx = len(fallback_chunks)
            fallback_chunks.append(chunk)
            if chunk_idx == failing_chunk_idx:
                raise RuntimeError("chunk native failure")
            out = {}
            for code in chunk:
                mode = opt_plan[code]
                if mode == "omitted":
                    continue
                if mode == "valid":
                    out[code] = _FakeDataFrame(
                        data=[(1.23, 1790524800000)],
                        columns=["lastPrice", "time"],
                        index=[0],
                    )
                elif mode == "empty":
                    out[code] = _FakeDataFrame(data=[], columns=["lastPrice", "time"], index=[])
                elif mode == "multi_row":
                    out[code] = _FakeDataFrame(
                        data=[(1.0, 1), (2.0, 2)],
                        columns=["lastPrice", "time"],
                        index=[0, 1],
                    )
                elif mode == "dup_col":
                    out[code] = _FakeDataFrame(data=[(1.0, 2.0)], columns=["lastPrice", "lastPrice"], index=[0])
                elif mode == "non_df":
                    out[code] = {"not": "a dataframe"}
            return out

        ctx = SimpleNamespace(
            get_full_tick=lambda sel: dict(direct_ticks),
            get_market_data_ex=fake_market_data_ex,
        )
        runtime = StrategyRuntime(ctx, {})
        result = runtime.dispatch("ticks", {"selectors": selectors})

        # Fallback only called for missing .SHO/.SZO in chunks <= 16 preserving order.
        if not expected_missing_opts:
            assert fallback_chunks == []
        else:
            assert all(1 <= len(ch) <= 16 for ch in fallback_chunks)
            assert [c for ch in fallback_chunks for c in ch] == expected_missing_opts
            assert all(c.endswith((".SHO", ".SZO")) for ch in fallback_chunks for c in ch)

        # Direct ticks always survive intact.
        for code, val in direct_ticks.items():
            assert result[code] == val

        # Exactly the valid options in non-failing chunks are recovered; malformed ones are isolated.
        for chunk_idx, chunk in enumerate(fallback_chunks):
            for code in chunk:
                if chunk_idx != failing_chunk_idx and opt_plan[code] == "valid":
                    assert result[code] == {"lastPrice": 1.23, "time": 1790524800000}
                else:
                    assert code not in result

    # 2) Commit 03d7a6c: 50 randomized trials on StrategyReader option-discovery methods & 16-item chunking.
    for trial in range(50):
        dispatched = []

        def fake_request(op, args):
            dispatched.append((op, args))
            if op == "option_codes":
                return [f"1000{trial:02d}01.SHO"]
            if op == "option_map":
                return {"510050.SH": [f"1000{trial:02d}01.SHO"]}
            if op == "option_details":
                assert 1 <= len(args["codes"]) <= 16
                return {c: {"code": c} for c in args["codes"]}
            raise AssertionError(f"unexpected op {op}")

        reader = StrategyReader(SimpleNamespace(request=fake_request))
        assert reader.get_option_codes("510050.SH") == [f"1000{trial:02d}01.SHO"]
        assert reader.get_option_underlying_map() == {"510050.SH": [f"1000{trial:02d}01.SHO"]}

        n_opts = rng.randint(0, 50)
        opt_codes = [f"{10000000 + i:08d}.SHO" for i in range(n_opts)]
        details = reader.get_contract_records(opt_codes)
        assert details == {c: {"code": c} for c in opt_codes}
        detail_calls = [args["codes"] for op, args in dispatched if op == "option_details"]
        assert all(1 <= len(g) <= 16 for g in detail_calls)
        assert [c for g in detail_calls for c in g] == opt_codes

        if n_opts >= 1:
            with pytest.raises(ValueError, match="duplicate"):
                reader.get_option_details([opt_codes[0], opt_codes[0]])


