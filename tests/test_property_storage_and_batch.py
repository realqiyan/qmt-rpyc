"""Property-based regressions for batching, coverage evidence, midnight boundaries, and adjustments (Q3-Q4)."""
from dataclasses import replace
from datetime import date, datetime, time as dt_time, timedelta, timezone
import logging
import random
from types import MappingProxyType, SimpleNamespace

import pytest

from qmt_rpyc.adapters import batch as batch_module
from qmt_rpyc.adapters.batch import read_batch
from qmt_rpyc.adapters.bigqmt.bridge_runtime import BAR_FIELDS
from qmt_rpyc.adapters.bigqmt.market import MarketAdapter
from qmt_rpyc.adapters.errors import ItemFailure, ProviderError
from qmt_rpyc.adapters.storage_evidence import BigQmtCoverage, QmtCoverage
from qmt_rpyc.contracts.common import BatchResult, CodesRequest, Failure, ItemError, Success
from qmt_rpyc.contracts.market import DailyBar, DailyBarSeries, DailyBarsQuery, TradingDatesRequest
from qmt_rpyc.contracts.operations import OPERATIONS
from qmt_rpyc.contracts.reference import DividendEvent, DividendQuery
from qmt_rpyc.contracts.system import Capabilities, Capability
from qmt_rpyc.storage.adjustment import AdjustmentPolicy, UnsupportedDerivation
from qmt_rpyc.market_time import SHANGHAI
from qmt_rpyc.storage.policy import Freshness, StorageConfig
from qmt_rpyc.storage.repository import Partition, Repository
from qmt_rpyc.storage.service import PersistentData, QueryTime
from qmt_rpyc.transport.messages import invoke

UTC = timezone.utc


def _make_daily_bar(trade_date, close=10.0, volume=100):
    source_time = datetime.combine(trade_date, dt_time.min, SHANGHAI).astimezone(UTC)
    return DailyBar(
        trade_date=trade_date,
        source_time=source_time,
        open=close,
        high=close * 1.02,
        low=close * 0.98,
        close=close,
        previous_close=close,
        volume=volume,
        turnover=close * volume,
        open_interest=0,
        source_suspension_flag=0,
        settlement_price=0.0,
    )


def _make_dividend_event(
    event_date,
    *,
    offset_seconds=0,
    dr=0.95,
    interest=0.5,
    stock_bonus=0.0,
    stock_gift=0.0,
    allotment_quantity=0.0,
    allotment_price=0.0,
    source_gugai=0.0,
):
    event_at = datetime.combine(event_date, dt_time.min, UTC) + timedelta(seconds=offset_seconds)
    return DividendEvent(
        event_date=event_date,
        source_event_at=event_at,
        dr=dr,
        interest=interest,
        stock_bonus=stock_bonus,
        stock_gift=stock_gift,
        allotment_quantity=allotment_quantity,
        allotment_price=allotment_price,
        source_gugai=source_gugai,
    )


def _all_available_capabilities():
    return Capabilities(
        operations=MappingProxyType({name: Capability(True, "bigqmt", None) for name in OPERATIONS}),
    )


def _make_storage_source(
    *,
    get_daily_bars,
    get_trading_dates,
    get_dividend_events,
    get_details=None,
):
    if get_details is None:
        def get_details(req):
            return BatchResult(tuple(
                Failure(code, ItemError("NOT_FOUND", "not listed"))
                for code in req.codes
            ))

    return SimpleNamespace(
        capabilities=_all_available_capabilities(),
        market=SimpleNamespace(
            get_daily_bars=get_daily_bars,
            get_trading_dates=get_trading_dates,
        ),
        reference=SimpleNamespace(
            get_dividend_events=get_dividend_events,
        ),
        instruments=SimpleNamespace(
            get_details=get_details,
            list_option_underlyings=lambda req: (),
        ),
        options=SimpleNamespace(
            get_contract_details=lambda req: BatchResult(()),
            get_expiry_dates=lambda req: None,
        ),
        financials=SimpleNamespace(
            get_reports=lambda req: BatchResult(()),
        ),
    )



# ===========================================================================
# Cluster Q3 (93cbb0f, 9ee4294, 3301c7e, d55e86f, 954a8d9, 4097ad4): Batching
# ===========================================================================


def test_q3_empty_codes_short_circuit_zero_workers_and_zero_calls(monkeypatch):
    """Commits 93cbb0f, 9ee4294, 3301c7e, d55e86f: empty codes never spawn workers or call source."""
    rng = random.Random(30301)

    def forbid_pool(*args, **kwargs):
        raise AssertionError("ThreadPoolExecutor must not be instantiated for empty batch")

    monkeypatch.setattr(batch_module, "ThreadPoolExecutor", forbid_pool)
    logger = logging.getLogger("test.q3.empty")

    for _ in range(50):
        workers = rng.randint(1, 32)
        calls = []
        result = read_batch((), int, lambda c: calls.append(c), workers, logger=logger, missing_message="missing")
        assert result == BatchResult(())
        assert calls == []

    # Invalid worker counts must always raise ValueError (incl. bool).
    for bad_workers in (0, -1, -100, True, False, 1.5, "4", None):
        with pytest.raises(ValueError, match="workers"):
            read_batch((), int, lambda c: c, bad_workers, logger=logger, missing_message="missing")

    # MarketAdapter empty codes never call reader.
    reader = SimpleNamespace(
        get_full_ticks=lambda *a, **k: pytest.fail("get_full_ticks called on empty codes"),
        get_daily_bars=lambda *a, **k: pytest.fail("get_daily_bars called on empty codes"),
    )
    adapter = MarketAdapter(reader)
    assert adapter.get_ticks(CodesRequest(())) == BatchResult(())
    assert adapter.get_daily_bars(DailyBarsQuery(())) == BatchResult(())

    # Transport invoke short-circuits non-mutation empty-code requests without RPC.
    fake_conn = SimpleNamespace(root=SimpleNamespace(call=lambda *a: pytest.fail("RPC called on empty codes")))
    assert invoke(fake_conn, "market.get_ticks", CodesRequest(())) == BatchResult(())
    assert invoke(fake_conn, "market.get_daily_bars", DailyBarsQuery(())) == BatchResult(())


def test_q3_partial_failure_batches_preserve_order_and_isolate_siblings():
    """Commits 93cbb0f, 954a8d9, d55e86f, 4097ad4: exact input order & per-item error isolation."""
    rng = random.Random(30302)
    logger = logging.getLogger("test.q3.partial")

    for trial in range(100):
        n = rng.randint(1, 35)
        workers = rng.randint(1, 6)
        codes = tuple(f"{100000 + trial * 100 + i:06d}.SH" for i in range(n))
        shuffled = list(codes)
        rng.shuffle(shuffled)
        codes = tuple(shuffled)

        plan = {}
        for idx, code in enumerate(codes):
            mode = rng.choice(["ok", "ok", "ok", "none", "item_fail", "source_err", "value_err", "type_err", "key_err", "overflow_err"])
            plan[code] = (mode, idx * 7 + trial)

        def getter(code):
            mode, payload = plan[code]
            if mode == "ok":
                return payload
            if mode == "none":
                return None
            if mode == "item_fail":
                raise ItemFailure("NOT_OPTION", f"not option {code}")
            if mode == "source_err":
                raise ProviderError("SOURCE_ERROR", "op", f"boom {code}")
            if mode == "value_err":
                raise ValueError("bad value")
            if mode == "type_err":
                raise TypeError("bad type")
            if mode == "key_err":
                raise KeyError("missing key")
            raise OverflowError("overflow")

        result = read_batch(codes, int, getter, workers, logger=logger, missing_message="absent")
        assert tuple(item.code for item in result.items) == codes

        for item in result.items:
            mode, payload = plan[item.code]
            if mode == "ok":
                assert isinstance(item, Success)
                assert item.value == payload
            elif mode == "none":
                assert isinstance(item, Failure)
                assert item.error == ItemError("NOT_FOUND", "absent")
            elif mode == "item_fail":
                assert isinstance(item, Failure)
                assert item.error.error_type == "NOT_OPTION"
            elif mode == "source_err":
                assert isinstance(item, Failure)
                assert item.error.error_type == "SOURCE_ERROR"
            else:
                assert isinstance(item, Failure)
                assert item.error.error_type == "INVALID_RESULT"

    # Fatal provider errors (NOT_CONNECTED, API_UNAVAILABLE) must propagate, never be swallowed.
    for fatal_cat in ("NOT_CONNECTED", "API_UNAVAILABLE"):
        def fatal_getter(code):
            if code == "000002.SZ":
                raise ProviderError(fatal_cat, "op", "fatal")
            return 1

        with pytest.raises(ProviderError) as exc_info:
            read_batch(("000001.SZ", "000002.SZ", "000003.SZ"), int, fatal_getter, 2, logger=logger, missing_message="m")
        assert exc_info.value.category == fatal_cat


def test_q3_daily_bar_chunking_equivalence_across_random_sizes():
    """Commits 93cbb0f, 3301c7e, f653d66: DAILY_BAR_BATCH_SIZE=50 chunking matches unchunked reads."""
    rng = random.Random(30303)
    assert MarketAdapter.DAILY_BAR_BATCH_SIZE == 50

    boundary_sizes = [0, 1, 49, 50, 51, 99, 100, 101, 150, 160]
    random_sizes = [rng.randint(0, 160) for _ in range(50)]

    class _UnchunkedMarketAdapter(MarketAdapter):
        DAILY_BAR_BATCH_SIZE = 10_000

    for trial, size in enumerate(boundary_sizes + random_sizes):
        codes = tuple(f"{600000 + i:06d}.SH" for i in range(size))
        omitted = {c for c in codes if rng.random() < 0.08}
        day_base = date(2026, 3, 2)
        bar_data = {}
        for idx, c in enumerate(codes):
            if c in omitted:
                continue
            n_days = rng.randint(1, 3)
            indices = [(day_base + timedelta(days=d)).strftime("%Y%m%d") for d in range(n_days)]
            rows = [
                [
                    10.0 + idx * 0.1 + d,
                    10.5 + idx * 0.1 + d,
                    9.5 + idx * 0.1 + d,
                    10.2 + idx * 0.1 + d,
                    1000 + idx,
                    10200.0 + idx,
                    0.0,
                    0,
                    10.0 + idx * 0.1,
                    0,
                    int(datetime.combine(day_base + timedelta(days=d), dt_time.min, SHANGHAI).timestamp() * 1000),
                ]
                for d in range(n_days)
            ]
            bar_data[c] = {"columns": list(BAR_FIELDS), "index": indices, "data": rows}

        seen_chunks = []

        def fake_get_daily_bars(chunk, start, end, count, adjustment, fill_data):
            seen_chunks.append(list(chunk))
            return {c: bar_data[c] for c in chunk if c in bar_data}

        chunked_adapter = MarketAdapter(SimpleNamespace(get_daily_bars=fake_get_daily_bars), workers=4)
        unchunked_adapter = _UnchunkedMarketAdapter(
            SimpleNamespace(get_daily_bars=lambda ch, *a: {c: bar_data[c] for c in ch if c in bar_data}),
            workers=4,
        )

        query = DailyBarsQuery(codes, start=day_base, end=day_base + timedelta(days=5), adjustment="none", fill_data=False)
        chunked_res = chunked_adapter.get_daily_bars(query)
        unchunked_res = unchunked_adapter.get_daily_bars(query)

        assert chunked_res == unchunked_res, f"mismatch on trial {trial} (size={size})"
        if size == 0:
            assert seen_chunks == []
        else:
            assert all(1 <= len(ch) <= 50 for ch in seen_chunks)
            assert [c for ch in seen_chunks for c in ch] == list(codes)


# ===========================================================================
# Cluster Q4 (d372ae6, f653d66): Coverage evidence, midnight QueryTime, Adj
# ===========================================================================


def test_q4_qmt_coverage_daily_bars_iff_exact_session_match():
    """Commits d372ae6, f653d66: QmtCoverage.assess('daily_bars') iff exact session match."""
    rng = random.Random(40401)
    base_today = date(2026, 6, 15)
    clock_now = datetime.combine(base_today, dt_time(14, 0), SHANGHAI).astimezone(UTC)

    for _ in range(150):
        # Choose bounded vs open vs counted request and end vs today.
        start_offset = rng.randint(5, 25)
        span = rng.randint(0, 12)
        start = base_today - timedelta(days=start_offset)
        end = start + timedelta(days=span)
        if rng.random() < 0.15:
            end = base_today + timedelta(days=rng.randint(0, 2))

        use_open_start = rng.random() < 0.1
        use_open_end = rng.random() < 0.1
        use_count = (not use_open_start) and rng.random() < 0.1
        adjustment = rng.choice(["none", "none", "none", "front", "back"])
        fill_data = rng.random() < 0.15
        suffix = rng.choice(["SH", "SZ", "SH", "SZ", "SHO", "SZO", "BJ"])
        code = f"600001.{suffix}"

        req_start = None if (use_open_start or use_count) else start
        req_end = None if use_open_end else end
        req_count = rng.randint(1, 5) if use_count else None
        req = DailyBarsQuery((code,), start=req_start, end=req_end, count=req_count, adjustment=adjustment, fill_data=fill_data)

        # Build candidate sessions within [start, end] (or intentionally corrupt).
        all_days = [start + timedelta(days=i) for i in range(max(0, (end - start).days + 1))]
        if all_days:
            k = rng.randint(0, len(all_days))
            sessions = sorted(rng.sample(all_days, k))
        else:
            sessions = []

        corrupt_sessions = rng.choice(["ok", "ok", "ok", "ok", "unsorted", "dup", "oob"])
        if corrupt_sessions == "unsorted" and len(sessions) >= 2:
            sessions = list(reversed(sessions))
        elif corrupt_sessions == "dup" and sessions:
            sessions = sessions + [sessions[0]]
        elif corrupt_sessions == "oob" and sessions:
            sessions = sessions + [end + timedelta(days=1)]

        # Build rows: exact match, subset-with-gap, superset, or empty.
        row_mode = rng.choice(["exact", "exact", "exact", "drop_one", "empty", "extra"])
        if row_mode == "exact":
            row_dates = list(sessions)
        elif row_mode == "drop_one" and sessions:
            drop_idx = rng.randrange(len(sessions))
            row_dates = [d for i, d in enumerate(sessions) if i != drop_idx]
        elif row_mode == "empty":
            row_dates = []
        else:
            row_dates = list(sessions) + [end + timedelta(days=2)]

        rows = tuple(_make_daily_bar(d) for d in row_dates)
        market = SimpleNamespace(get_trading_dates=lambda _r: tuple(sessions))
        cov = QmtCoverage(market, clock=lambda: clock_now)
        proof = cov.assess("daily_bars", req, rows, start, end)

        expected = (
            req.start is not None
            and req.end is not None
            and req.count is None
            and end < base_today
            and req.adjustment == "none"
            and not req.fill_data
            and suffix in ("SH", "SZ")
            and bool(rows)
            and bool(sessions)
            and tuple(sessions) == tuple(sorted(set(sessions)))
            and all(start <= d <= end for d in sessions)
            and tuple(r.trade_date for r in rows) == tuple(sessions)
        )
        assert proof.reusable is expected


def test_q4_bigqmt_coverage_dividend_events_iff_closed_unique_in_range():
    """Commits d372ae6, f653d66: BigQmtCoverage.assess('dividend_events') exact iff property."""
    rng = random.Random(40402)
    today = date(2026, 7, 10)
    clock_now = datetime.combine(today, dt_time(10, 0), SHANGHAI).astimezone(UTC)
    cov = BigQmtCoverage(SimpleNamespace(), clock=lambda: clock_now)

    for _ in range(150):
        start = today + timedelta(days=rng.randint(-30, 3))
        end = today + timedelta(days=rng.randint(-20, 3))
        n = rng.randint(0, 6)
        rows = []
        for i in range(n):
            if start <= end and rng.random() < 0.85:
                ev_day = start + timedelta(days=rng.randint(0, (end - start).days))
            else:
                ev_day = end + timedelta(days=rng.choice([-3, 1, 2]))
            rows.append(_make_dividend_event(ev_day, offset_seconds=i * 60))

        # Optionally inject duplicate source_event_at.
        if rows and rng.random() < 0.25:
            dup_src = rng.choice(rows)
            rows.append(replace(dup_src, dr=0.91))

        req = DividendQuery("600000.SH", start=start if start <= end else None, end=end if start <= end else None)
        proof = cov.assess("dividend_events", req, tuple(rows), start, end)

        expected = (
            start <= end < today
            and len({r.source_event_at for r in rows}) == len(rows)
            and all(start <= r.event_date <= end for r in rows)
        )
        assert proof.reusable is expected


def test_q4_closed_day_persistence_boundary_across_midnight_crossings(tmp_path):
    """Commits d372ae6, f653d66: no bar or trading date >= QueryTime.today enters storage across midnight."""
    rng = random.Random(40403)
    db_path = tmp_path / "midnight.sqlite3"
    cfg = StorageConfig.from_config({"cache_path": str(db_path)}, tmp_path)

    for trial in range(60):
        day0 = date(2026, 1, 10) + timedelta(days=trial * 3)
        # Start just before Shanghai midnight on day0.
        started = datetime.combine(day0, dt_time(23, 59, 59), SHANGHAI).astimezone(UTC)
        jump_days = rng.randint(1, 5)
        now_box = [started]

        start = day0 - timedelta(days=rng.randint(3, 8))
        all_days = tuple(start + timedelta(days=i) for i in range((day0 - start).days + 1))
        code = f"{600000 + trial:06d}.SH"

        def fake_bars(req):
            # Advance clock past Shanghai midnight mid-request!
            now_box[0] = started + timedelta(days=jump_days, seconds=5)
            lo = req.start or start
            hi = req.end or day0
            selected = tuple(_make_daily_bar(d, 10.0 + i) for i, d in enumerate(all_days) if lo <= d <= hi)
            return BatchResult((Success(req.codes[0], DailyBarSeries(selected, req.adjustment)),))

        def fake_dates(req):
            now_box[0] = started + timedelta(days=jump_days, seconds=5)
            lo = req.start or start
            hi = req.end or day0
            return tuple(d for d in all_days if lo <= d <= hi)

        source = _make_storage_source(
            get_daily_bars=fake_bars,
            get_trading_dates=fake_dates,
            get_dividend_events=lambda req: (),
        )
        repo = Repository(db_path, f"midnight-scope-{trial}")
        try:
            ev = BigQmtCoverage(source.market, clock=lambda: now_box[0])
            svc = PersistentData(source, repo, cfg.policies, clock=lambda: now_box[0], evidence=ev)

            # Query through day0 (open day at request start) while clock crosses midnight mid-call.
            res_bars = svc.daily_bars(DailyBarsQuery((code,), start=start, end=day0, adjustment="none", fill_data=False))
            assert isinstance(res_bars.items[0], Success)
            # Reset clock to started for trading_dates query too.
            now_box[0] = started
            res_dates = svc.trading_dates(TradingDatesRequest("SH", start=start, end=day0))
            assert day0 in res_dates

            # Inspect persisted SQLite state: NOTHING >= day0 may be persisted or covered!
            read_now = started + timedelta(days=jump_days + 1)
            stored_bars = repo.read(Partition("daily_bars", code), date.min, date.max, Freshness("forever"), read_now)
            if stored_bars is not None:
                assert all(r.trade_date < day0 for r in stored_bars.rows)
                assert all(hi < day0 for _, hi in stored_bars.coverage)

            stored_dates = repo.read(Partition("trading_dates", "SH"), date.min, date.max, Freshness("forever"), read_now)
            if stored_dates is not None:
                assert all(d < day0 for d in stored_dates.rows)
                assert all(hi < day0 for _, hi in stored_dates.coverage)
        finally:
            repo.close()

    # Direct randomized property on historical_write boundary across 100 random intervals.
    repo = Repository(db_path, "hist-write-direct")
    try:
        dummy_source = _make_storage_source(
            get_daily_bars=lambda r: BatchResult(()),
            get_trading_dates=lambda r: (),
            get_dividend_events=lambda r: (),
        )
        svc = PersistentData(dummy_source, repo, cfg.policies)
        for _ in range(100):
            q_day = date(2026, 5, 1) + timedelta(days=rng.randint(0, 60))
            ctx = QueryTime(datetime.combine(q_day, dt_time(rng.randint(0, 23), 30), SHANGHAI).astimezone(UTC))
            s = q_day + timedelta(days=rng.randint(-15, 2))
            e = s + timedelta(days=rng.randint(0, 20))
            dates = tuple(s + timedelta(days=i) for i in range((e - s).days + 1))
            req = TradingDatesRequest("SH", start=s, end=e)
            write = svc.historical_write(Partition("trading_dates", "SH"), req, dates, s, e, ctx, lambda d: d)
            if write is not None:
                assert write.end < ctx.today
                assert all(d < ctx.today for d in write.rows)
    finally:
        repo.close()


def test_q4_adjustment_policy_gugai_cutoff_and_cached_derivation_equivalence(tmp_path):
    """Commits d372ae6, f653d66: AdjustmentPolicy gugai rejection, event_cutoff & cached==direct."""
    rng = random.Random(40404)
    policy = AdjustmentPolicy()
    modes = ("front", "back", "front_ratio", "back_ratio")

    # 1) 150 randomized trials on supports(), derive() gugai handling, and relevant_events().
    dummy_svc = PersistentData(SimpleNamespace(), SimpleNamespace(), {})
    for _ in range(150):
        mode = rng.choice(modes)
        base = date(2025, 1, 1)
        bar_days = sorted(rng.sample([base + timedelta(days=i) for i in range(1, 60)], rng.randint(2, 12)))
        rows = tuple(_make_daily_bar(d, close=round(rng.uniform(5.0, 50.0), 2)) for d in bar_days)

        n_events = rng.randint(0, 6)
        events = []
        for idx in range(n_events):
            ev_day = base + timedelta(days=rng.randint(0, 70))
            gugai = rng.choice([0.0, 0.0, 0.0, 0.0, round(rng.uniform(0.05, 1.0), 3)])
            events.append(
                _make_dividend_event(
                    ev_day,
                    offset_seconds=idx * 10,
                    dr=round(rng.uniform(0.7, 1.3), 4),
                    interest=round(rng.uniform(0.0, 1.5), 3),
                    stock_bonus=round(rng.uniform(0.0, 0.3), 3),
                    stock_gift=round(rng.uniform(0.0, 0.2), 3),
                    source_gugai=gugai,
                )
            )
        events = tuple(events)

        # supports() iff all supplied events have source_gugai == 0.
        assert policy.supports(events, mode) is all(e.source_gugai == 0 for e in events)
        assert not policy.supports(events, "unknown_mode")

        # derive() rejects iff ANY relevant event has source_gugai != 0.
        is_front = mode.startswith("front")
        boundary = min(bar_days) if is_front else max(bar_days)
        relevant = tuple(e for e in events if (e.event_date > boundary if is_front else e.event_date <= boundary))
        has_relevant_gugai = any(e.source_gugai != 0 for e in relevant)
        if has_relevant_gugai:
            with pytest.raises(UnsupportedDerivation):
                policy.derive(rows, events, mode)
        else:
            derived = policy.derive(rows, events, mode)
            assert len(derived) == len(rows)
            assert tuple(r.trade_date for r in derived) == tuple(bar_days)

        # relevant_events respects event_cutoff AND mode boundary.
        cutoff = None if rng.random() < 0.3 else base + timedelta(days=rng.randint(0, 70))
        req = DailyBarsQuery(("600000.SH",), start=bar_days[0], end=bar_days[-1], adjustment=mode, fill_data=False, event_cutoff=cutoff)
        rel = dummy_svc.relevant_events(req, events, bar_days[0], bar_days[-1])
        expected_rel = tuple(
            e for e in events
            if (cutoff is None or e.event_date <= cutoff)
            and (e.event_date > bar_days[0] if is_front else e.event_date <= bar_days[-1])
        )
        assert rel == expected_rel

    # 2) 50 randomized end-to-end cached history vs direct AdjustmentPolicy.derive equivalence.
    db_path = tmp_path / "adj_cache.sqlite3"
    cfg = StorageConfig.from_config({"cache_path": str(db_path)}, tmp_path)
    today = date(2026, 6, 1)
    now = datetime.combine(today, dt_time(12, 0), SHANGHAI).astimezone(UTC)
    repo = Repository(db_path, "adj-equiv")
    try:
        for trial in range(50):
            mode = rng.choice(modes)
            code = f"{601000 + trial:06d}.SH"
            # Disjoint 20-day windows per trial so each trial tests its own random SH calendar.
            start = date(2022, 1, 1) + timedelta(days=trial * 25)
            end = start + timedelta(days=19)
            sessions = tuple(sorted(rng.sample([start + timedelta(days=i) for i in range(20)], rng.randint(4, 12))))
            raw_rows = tuple(_make_daily_bar(d, close=round(rng.uniform(8.0, 40.0), 2)) for d in sessions)

            n_ev = rng.randint(0, 4)
            ev_list = tuple(
                _make_dividend_event(
                    start + timedelta(days=rng.randint(-5, 30)),
                    offset_seconds=i * 30,
                    dr=round(rng.uniform(0.8, 1.25), 4),
                    interest=round(rng.uniform(0.0, 1.0), 2),
                    stock_bonus=round(rng.uniform(0.0, 0.2), 2),
                    source_gugai=0.0,
                )
                for i in range(n_ev)
            )
            cutoff = None if rng.random() < 0.4 else start + timedelta(days=rng.randint(0, 25))

            source_calls = []

            def make_bars_fn(r_rows):
                def _get_bars(req):
                    source_calls.append(("bars", req))
                    lo = req.start or start
                    hi = req.end or end
                    subset = tuple(r for r in r_rows if lo <= r.trade_date <= hi)
                    return BatchResult((Success(req.codes[0], DailyBarSeries(subset, req.adjustment)),))
                return _get_bars

            def make_dates_fn(sess):
                def _get_dates(req):
                    return tuple(d for d in sess if (not req.start or d >= req.start) and (not req.end or d <= req.end))
                return _get_dates

            def make_events_fn(evs):
                def _get_events(req):
                    return tuple(e for e in evs if (not req.start or e.event_date >= req.start) and (not req.end or e.event_date <= req.end))
                return _get_events

            src = _make_storage_source(
                get_daily_bars=make_bars_fn(raw_rows),
                get_trading_dates=make_dates_fn(sessions),
                get_dividend_events=make_events_fn(ev_list),
            )
            ev_policy = BigQmtCoverage(src.market, clock=lambda: now)
            svc = PersistentData(src, repo, cfg.policies, clock=lambda: now, evidence=ev_policy)

            # Seed unadjusted cache [start, end].
            seed_res = svc.daily_bars(DailyBarsQuery((code,), start=start, end=end, adjustment="none", fill_data=False))
            assert seed_res.require_all()[code].rows == raw_rows
            calls_after_seed = len(source_calls)

            # Query adjusted series — must serve from cached raw bars without refetching bars.
            adj_query = DailyBarsQuery((code,), start=start, end=end, adjustment=mode, fill_data=False, event_cutoff=cutoff)
            cached_adj = svc.daily_bars(adj_query).require_all()[code]
            assert len(source_calls) == calls_after_seed

            cut_events = tuple(e for e in ev_list if cutoff is None or e.event_date <= cutoff)
            direct_rows = policy.derive(raw_rows, cut_events, mode)
            assert cached_adj.rows == direct_rows
            assert cached_adj.adjustment == mode
    finally:
        repo.close()


