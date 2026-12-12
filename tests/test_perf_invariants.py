"""Bit-identity and strict-boundary regression tests for codec, storage, adjustment, and bridge optimizations."""
import ast
import struct
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import List, Literal, Optional, Tuple, TypeVar, Union

import pytest

from qmt_rpyc.adapters.bigqmt import strategy as bigqmt_strategy
from qmt_rpyc.adapters.bigqmt.bridge_runtime import StrategyRuntime, frame, plain
from qmt_rpyc.contracts.common import BatchResult, CachedCodesRequest, Failure, ItemError, Success
from qmt_rpyc.contracts.errors import ProtocolError
from qmt_rpyc.contracts.instruments import DatePlaceholder, Instrument, KnownDate, SourceDate
from qmt_rpyc.contracts.market import DailyBar, DailyBarSeries, Tick
from qmt_rpyc.contracts.operations import CONTRACT_HASH
from qmt_rpyc.contracts.reference import DividendEvent, IndexWeights
from qmt_rpyc.storage.adjustment import AdjustmentPolicy, PRICE_FIELDS, UnsupportedDerivation
from qmt_rpyc.market_time import SHANGHAI
from qmt_rpyc.storage.policy import Freshness, StorageConfig
from qmt_rpyc.storage.repository import Partition, Repository, Write
from qmt_rpyc.transport import codec

NOW = datetime(2026, 9, 29, 1, 0, tzinfo=timezone.utc)
START = date(2026, 9, 21)
END = date(2026, 9, 25)


def _bar(day, close=10.0, **overrides):
    base = DailyBar(
        trade_date=day,
        source_time=datetime(day.year, day.month, day.day, 0, 0, tzinfo=timezone.utc),
        open=close - 0.1,
        high=close + 0.2,
        low=close - 0.3,
        close=close,
        previous_close=close - 0.05,
        volume=1000,
        turnover=10000.0,
        open_interest=0,
        source_suspension_flag=0,
        settlement_price=0.0,
    )
    return replace(base, **overrides) if overrides else base


def _instrument(idx):
    return Instrument(
        source_exchange='SH',
        source_instrument_id=f'{idx:06d}',
        name=f'Stock {idx}',
        created_date=DatePlaceholder('0'),
        listed_date=KnownDate(START),
        expiry_date=DatePlaceholder('0'),
        float_volume=100.0 + idx,
        total_volume=200.0 + idx,
        source_volume_multiple=100,
        delivery_end_date=None,
    )


def test_codec_validate_matches_encode_decode_normalization_and_strictness():
    # Int -> float normalization
    raw_bar = _bar(START, close=10)
    assert type(raw_bar.close) is int
    validated = codec.validate(DailyBar, raw_bar)
    assert type(validated.close) is float and validated.close == 10.0
    assert validated == codec.decode(DailyBar, codec.encode(raw_bar))

    # Non-UTC -> UTC datetime normalization
    sh_time = datetime(2026, 9, 21, 8, 0, tzinfo=SHANGHAI)
    sh_bar = _bar(START, source_time=sh_time)
    validated_sh = codec.validate(DailyBar, sh_bar)
    assert validated_sh.source_time == datetime(2026, 9, 21, 0, 0, tzinfo=timezone.utc)
    assert validated_sh.source_time.tzinfo is timezone.utc

    # Already normalized frozen instance returns without unnecessary copy
    clean_bar = _bar(START)
    assert codec.validate(DailyBar, clean_bar) is clean_bar

    # Dict -> MappingProxyType normalization
    weights = IndexWeights({'600000.SH': 1})
    val_weights = codec.validate(IndexWeights, weights)
    assert isinstance(val_weights.weights, MappingProxyType)
    assert type(val_weights.weights['600000.SH']) is float

    # Rejects bool for int/float, non-finite float, naive datetime, invalid literal
    with pytest.raises(ProtocolError):
        codec.validate(DailyBar, _bar(START, close=True))
    with pytest.raises(ProtocolError):
        codec.validate(DailyBar, _bar(START, volume=True))
    with pytest.raises(ProtocolError):
        codec.validate(DailyBar, _bar(START, close=float('nan')))
    with pytest.raises(ProtocolError):
        codec.validate(DailyBar, _bar(START, close=float('inf')))
    with pytest.raises(ProtocolError):
        codec.validate(DailyBar, _bar(START, source_time=datetime(2026, 9, 21, 0, 0)))
    with pytest.raises(ProtocolError):
        codec.validate(Success[int], Success('600000.SH', 1, status='bad'))


def test_codec_compiled_decoder_edge_cases():
    T = TypeVar('T')
    with pytest.raises(ProtocolError, match='unbound generic'):
        codec.decode(T, 1)
    assert codec.decode(Union[None, int], None) is None
    assert codec.decode(Union[None, int], 5) == 5
    with pytest.raises(ProtocolError, match='no declared union variant matches'):
        codec.decode(Optional[float], True)
    with pytest.raises(ProtocolError, match='no declared union variant matches'):
        codec.decode(Optional[float], float('nan'))
    with pytest.raises(ProtocolError, match='invalid literal'):
        codec.decode(Literal[1], True)
    assert codec.decode(Tuple[int, str], [1, 'a']) == (1, 'a')
    with pytest.raises(ProtocolError, match='fixed tuple length'):
        codec.decode(Tuple[int, str], [1])
    assert codec.decode(List[Optional[date]], [None, '2026-09-21']) == [None, START]
    assert codec.decode(SourceDate, {'kind': 'placeholder', 'raw': '0'}) == DatePlaceholder('0')
    assert codec.decode(SourceDate, {'kind': 'known', 'value': '2026-09-21'}) == KnownDate(START)
    with pytest.raises(ProtocolError):
        codec.decode(SourceDate, {'kind': 'known', 'value': 'not-a-date'})


def test_adjustment_derive_is_ieee754_bit_identical_including_duplicate_event_dates_and_nulls():
    rows = tuple(
        _bar(START + timedelta(days=i), close=10.0 + i * 0.37, open=None if i == 2 else 9.9 + i * 0.37)
        for i in range(10)
    )
    # Two distinct events sharing the same event_date to verify stable tie-breaking order.
    same_day = START + timedelta(days=4)
    events = (
        DividendEvent(START + timedelta(days=2), NOW, 1.07, 0.25, 0.1, 0.0, 0.0, 0.0, 0.0),
        DividendEvent(same_day, NOW + timedelta(seconds=1), 1.12, 0.5, 0.0, 0.05, 0.02, 5.0, 0.0),
        DividendEvent(same_day, NOW + timedelta(seconds=2), 1.03, 0.15, 0.2, 0.0, 0.0, 0.0, 0.0),
        DividendEvent(START + timedelta(days=8), NOW + timedelta(seconds=3), 1.05, 0.3, 0.0, 0.0, 0.0, 0.0, 0.0),
    )

    def reference(bar_rows, evs, mode):
        out = []
        for row in bar_rows:
            rel = [
                e for e in evs
                if (e.event_date > row.trade_date if mode.startswith('front') else e.event_date <= row.trade_date)
            ]
            rel.sort(key=lambda e: e.event_date)
            if mode.startswith('back'):
                rel.reverse()
            vals = {name: getattr(row, name) for name in PRICE_FIELDS}
            for e in rel:
                ratio = 1 + e.stock_bonus + e.stock_gift + e.allotment_quantity
                offset = e.allotment_price * e.allotment_quantity - e.interest
                for name, v in vals.items():
                    if v is None:
                        continue
                    if mode == 'front':
                        vals[name] = (v + offset) / ratio
                    elif mode == 'back':
                        vals[name] = v * ratio - offset
                    elif mode == 'front_ratio':
                        vals[name] = v / e.dr
                    elif mode == 'back_ratio':
                        vals[name] = v * e.dr
            out.append(replace(row, **vals))
        return tuple(out)

    policy = AdjustmentPolicy()
    for mode in ('front', 'back', 'front_ratio', 'back_ratio'):
        for input_rows in (rows, tuple(reversed(rows))):
            expected = reference(input_rows, events, mode)
            actual = policy.derive(input_rows, events, mode)
            assert actual == expected
            for exp_row, act_row in zip(expected, actual):
                for field in PRICE_FIELDS:
                    ev = getattr(exp_row, field)
                    av = getattr(act_row, field)
                    if ev is None or av is None:
                        assert ev is av
                    else:
                        assert struct.pack('!d', ev) == struct.pack('!d', av)

    bad_event = DividendEvent(same_day, NOW, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    with pytest.raises(UnsupportedDerivation, match='invalid event factor'):
        policy.derive(rows, (bad_event,), 'front')


def test_repository_read_many_matches_read_across_chunks_and_freshness(tmp_path):
    cfg = StorageConfig.from_config({}, tmp_path)
    repo = Repository(cfg.path, cfg.source_scope)
    codes = tuple(f'{i:06d}.SH' for i in range(520))
    old_time = NOW - timedelta(days=2)
    writes = tuple(
        Write(
            Partition('instruments', code),
            (_instrument(i),),
            date.min,
            date.max,
            True,
            old_time if i % 10 == 0 else NOW,
            'complete',
        )
        for i, code in enumerate(codes)
    )
    assert repo.write(writes)

    policy = Freshness('day')
    query_codes = codes + ('MISSING.SH',)
    batch = repo.read_many('instruments', query_codes, '', date.min, date.max, policy, NOW, 'complete')
    assert set(batch.keys()) == set(query_codes)
    for code in (codes[0], codes[1], codes[250], codes[519], 'MISSING.SH'):
        single = repo.read(Partition('instruments', code), date.min, date.max, policy, NOW, 'complete')
        assert batch[code] == single
    assert batch[codes[0]].state_updated is None
    assert batch[codes[1]].state_updated == NOW
    assert batch['MISSING.SH'].rows == () and batch['MISSING.SH'].state_updated is None
    repo.close()


def test_repository_concurrent_reads_and_writes_with_pooled_connections(tmp_path):
    cfg = StorageConfig.from_config({}, tmp_path)
    repo = Repository(cfg.path, cfg.source_scope)
    codes = tuple(f'{i:06d}.SH' for i in range(12))
    bars = tuple(_bar(START + timedelta(days=i)) for i in range(5))

    def writer(code):
        assert repo.write((Write(Partition('daily_bars', code), bars, START, END, True, NOW),))

    def reader(code):
        snap = repo.read(Partition('daily_bars', code), START, END, Freshness('forever'), NOW)
        assert snap is not None and snap.rows == bars

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(writer, codes))
        list(pool.map(reader, codes))
    assert not repo.health()['degraded']
    repo.close()


def test_bigqmt_strategy_build_parses_python36_and_encodes_gbk():
    source = bigqmt_strategy.build()
    ast.parse(source, feature_version=(3, 6))
    source.encode('gbk')

    root = Path('src/qmt_rpyc/adapters/bigqmt')
    for name in bigqmt_strategy.MODULES:
        text = (root / name).read_text(encoding='utf-8')
        ast.parse(text, feature_version=(3, 6))
        text.encode('gbk')

    # Verify daily_bars still rejects non-string mapping keys without double plain() traversal
    class _DF:
        columns = ['close']
        index = ['20260928']

        def itertuples(self, index=False, name=None):
            return iter([(10.0,)])

    _DF.__name__ = 'DataFrame'
    _DF.__module__ = 'pandas.core.frame'
    runtime = StrategyRuntime(SimpleNamespace(get_market_data_ex=lambda *a: {123: _DF()}), {})
    with pytest.raises(ValueError, match='non-string mapping key'):
        runtime.dispatch(
            'daily_bars',
            dict(codes=['000001.SZ'], start='20260928', end='', count=1, adjustment='none', fill_data=False),
        )


def test_contract_hash_remains_immutable():
    assert CONTRACT_HASH == '0412c8f30bbd8b35931f5e07a67adbd1f0ce309fdef30c57577d4bc9935abf18'


@pytest.mark.parametrize("convert", [codec.decode, codec.validate])
def test_cached_union_preserves_declared_variant_order(convert):
    # typing unions compare equal in both orders. The first successful
    # conversion still determines whether an integral value remains an int.
    assert type(convert(Union[float, int], 7)) is float
    assert type(convert(Union[int, float], 7)) is int
    assert type(convert(Union[float, int], 7)) is float


@pytest.mark.parametrize("convert", [codec.decode, codec.validate])
def test_cached_optional_keeps_null_diagnostics_in_declaration_order(convert):
    for model, expected in [
        (Union[None, Tuple[int, ...]], "expected null; expected JSON array"),
        (Optional[Tuple[int, ...]], "expected JSON array; expected null"),
    ]:
        assert convert(model, None) is None
        with pytest.raises(ProtocolError) as failure:
            convert(model, "bad")
        assert str(failure.value) == "no declared union variant matches: " + expected
