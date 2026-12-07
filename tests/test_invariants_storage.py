"""Formal proofs and exhaustive model checks for storage coverage and adjustment invariants."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from itertools import combinations
import math
import random

import pytest

from qmt_rpyc.contracts.market import DailyBar
from qmt_rpyc.contracts.reference import DividendEvent
from qmt_rpyc.storage.adjustment import AdjustmentPolicy, PRICE_FIELDS, UnsupportedDerivation, midnight
from qmt_rpyc.storage.coverage import DAY, covered, covered_suffix, gaps
from qmt_rpyc.storage.policy import Freshness, StorageConfig
from qmt_rpyc.storage.repository import Partition, Repository, Write

BASE_DAY = date(2026, 9, 21)
NOW = datetime(2026, 9, 29, 1, 0, 0, tzinfo=timezone.utc)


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



# ---------------------------------------------------------------------------
# 1. Exhaustive coverage interval algebra proof
# ---------------------------------------------------------------------------


def test_exhaustive_coverage_interval_algebra_over_six_day_universe():
    """Exhaustively prove gaps(), covered(), and covered_suffix() on all 1,562 subsets (k <= 3)."""
    days = tuple(BASE_DAY + timedelta(days=i) for i in range(6))
    all_intervals = tuple(
        (days[i], days[j])
        for i in range(len(days))
        for j in range(i, len(days))
    )
    assert len(all_intervals) == 21

    subsets = []
    for k in range(4):
        subsets.extend(combinations(all_intervals, k))
    assert len(subsets) == 1562  # C(21,0) + C(21,1) + C(21,2) + C(21,3)

    for subset in subsets:
        covered_days = {
            d for lo, hi in subset for d in days if lo <= d <= hi
        }
        # covered(d, I) exactness
        for d in days:
            assert covered(d, subset) is (d in covered_days)

        # gaps(s, e, I) exactness and canonical normal form for all 21 query windows
        for s, e in all_intervals:
            result = gaps(s, e, subset)
            # Strictly sorted, disjoint, non-adjacent, inside [s, e]
            for idx, (a, b) in enumerate(result):
                assert s <= a <= b <= e
                if idx > 0:
                    assert result[idx - 1][1] + DAY < a
            gap_days = {d for a, b in result for d in days if a <= d <= b}
            expected_missing = {d for d in days if s <= d <= e and d not in covered_days}
            assert gap_days == expected_missing

        # covered_suffix(e, I) exactness for all 6 endpoints
        for idx_e, e in enumerate(days):
            actual = covered_suffix(e, subset)
            if e not in covered_days:
                assert actual is None
            else:
                lo_idx = idx_e
                while lo_idx > 0 and days[lo_idx - 1] in covered_days:
                    lo_idx -= 1
                assert actual == days[lo_idx]


def test_coverage_algebra_extreme_date_bounds_and_inverted_intervals():
    assert gaps(date.min, date.min, ((date.min, date.min),)) == ()
    assert gaps(date.max, date.max, ((date.max, date.max),)) == ()
    assert gaps(date.min, date.max, ((date.min, date.max),)) == ()
    assert covered_suffix(date.min, ((date.min, date.min),)) == date.min
    assert covered_suffix(date.max, ((date.min, date.max),)) == date.min

    d1, d2, d5 = BASE_DAY, BASE_DAY + DAY, BASE_DAY + timedelta(days=4)
    inverted_cases = (
        ((d5, d1),),
        ((d1, d5), (d5, d2)),
        ((d2, d1), (d1, d5)),
    )
    for bad in inverted_cases:
        with pytest.raises(ValueError):
            gaps(d1, d5, bad)
        with pytest.raises(ValueError):
            covered_suffix(d5, bad)
        with pytest.raises(ValueError):
            covered(d2, bad)


# ---------------------------------------------------------------------------
# 2. Reusable-coverage data integrity proof
# ---------------------------------------------------------------------------


def test_unverified_preserve_coverage_writes_never_corrupt_reusable_intervals(tmp_path):
    """State-machine proof that reusable=False, preserve_coverage=True never mutates verified days."""
    cfg = StorageConfig.from_config({}, tmp_path)
    repo = Repository(cfg.path, cfg.source_scope)
    try:
        days = tuple(BASE_DAY + timedelta(days=i) for i in range(10))
        bar_part = Partition('daily_bars', '600000.SH')
        div_part = Partition('dividend_events', '600000.SH')

        # Seed verified daily_bars on [days[2], days[6]] with days[4] intentionally suspended (0 rows).
        verified_bars = {
            days[2]: _bar(days[2], close=10.0),
            days[3]: _bar(days[3], close=11.0),
            days[5]: _bar(days[5], close=12.0),
            days[6]: _bar(days[6], close=13.0),
        }
        assert repo.write((Write(
            bar_part,
            tuple(verified_bars.values()),
            days[2],
            days[6],
            reusable=True,
            updated=NOW,
        ),))

        # Seed verified dividend_events with multi-position rows on days[3] and 0 rows on days[4].
        ev_a = DividendEvent(days[3], NOW, 1.1, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0)
        ev_b = DividendEvent(days[3], NOW + timedelta(seconds=1), 1.2, 0.0, 0.2, 0.0, 0.0, 0.0, 0.0)
        ev_c = DividendEvent(days[5], NOW + timedelta(seconds=2), 1.05, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0)
        assert repo.write((Write(
            div_part,
            (ev_a, ev_b, ev_c),
            days[2],
            days[6],
            reusable=True,
            updated=NOW,
        ),))

        # Adversarial unverified preserve_coverage=True writes covering subsets, overlaps, and supersets.
        for lo_idx, hi_idx in ((2, 6), (3, 5), (0, 4), (4, 9), (0, 9)):
            fake_bars = tuple(_bar(days[i], close=999.0 + i) for i in range(lo_idx, hi_idx + 1))
            assert repo.write((Write(
                bar_part,
                fake_bars,
                days[lo_idx],
                days[hi_idx],
                reusable=False,
                updated=NOW + timedelta(minutes=1),
                preserve_coverage=True,
            ),))
            # Multi-position ghost dividend rows inside verified range
            fake_divs = tuple(
                DividendEvent(days[i], NOW + timedelta(seconds=100 + i * 3 + pos), 9.9, 9.9, 0.0, 0.0, 0.0, 0.0, 0.0)
                for i in range(lo_idx, hi_idx + 1)
                for pos in range(3)
            )
            assert repo.write((Write(
                div_part,
                fake_divs,
                days[lo_idx],
                days[hi_idx],
                reusable=False,
                updated=NOW + timedelta(minutes=1),
                preserve_coverage=True,
            ),))

            snap_bars = repo.read(bar_part, days[2], days[6], Freshness('forever'), NOW + timedelta(hours=1))
            assert snap_bars.coverage == ((days[2], days[6]),)
            assert snap_bars.rows == tuple(verified_bars[d] for d in sorted(verified_bars))

            snap_divs = repo.read(div_part, days[2], days[6], Freshness('forever'), NOW + timedelta(hours=1))
            assert snap_divs.coverage == ((days[2], days[6]),)
            assert snap_divs.rows == (ev_a, ev_b, ev_c)

        # Out-of-bounds row in an unverified preserve_coverage write must still fail loud and roll back.
        bad_write = Write(
            bar_part,
            (_bar(days[9], close=888.0),),
            days[2],
            days[6],
            reusable=False,
            updated=NOW + timedelta(minutes=2),
            preserve_coverage=True,
        )
        assert not repo.write((bad_write,))

        # Deterministic randomized state-machine check (60 steps)
        rng = random.Random(20261207)
        sm_part = Partition('dividend_events', '000001.SZ')
        verified_cov_days = set()
        verified_rows_by_day = {}

        for step in range(60):
            i = rng.randrange(len(days))
            j = rng.randrange(i, len(days))
            lo, hi = days[i], days[j]
            is_reusable = rng.random() < 0.35
            ts = NOW + timedelta(seconds=step + 1)
            rows = []
            for idx in range(i, j + 1):
                cnt = rng.randrange(0, 3)
                for pos in range(cnt):
                    rows.append(DividendEvent(
                        days[idx],
                        ts + timedelta(microseconds=pos + 1),
                        1.0 + (step + 1) * 0.01,
                        float(step),
                        0.0,
                        0.0,
                        0.0,
                        0.0,
                        0.0,
                    ))
            rows = tuple(rows)
            assert repo.write((Write(
                sm_part,
                rows,
                lo,
                hi,
                reusable=is_reusable,
                updated=ts,
                preserve_coverage=not is_reusable,
            ),))
            if is_reusable:
                for idx in range(i, j + 1):
                    d = days[idx]
                    verified_cov_days.add(d)
                    verified_rows_by_day[d] = tuple(r for r in rows if r.event_date == d)

            snap = repo.read(sm_part, days[0], days[-1], Freshness('forever'), ts + timedelta(hours=1))
            snap_cov_days = {d for a, b in snap.coverage for d in days if a <= d <= b}
            assert snap_cov_days == verified_cov_days
            for d in verified_cov_days:
                actual_for_day = tuple(r for r in snap.rows if r.event_date == d)
                assert actual_for_day == verified_rows_by_day[d]
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 3. Adjustment algebraic invertibility & boundary proof
# ---------------------------------------------------------------------------


def test_adjustment_same_day_ordering_and_algebraic_invertibility():
    policy = AdjustmentPolicy()
    d_before = BASE_DAY
    d_same = BASE_DAY + timedelta(days=2)
    d_later = BASE_DAY + timedelta(days=4)
    d_after = BASE_DAY + timedelta(days=6)

    # Non-commuting same-day corporate actions: cash dividend (interest=2.0) then 2-for-1 split (bonus=1.0).
    same_day_pair = (
        DividendEvent(d_same, NOW, 1.25, 2.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        DividendEvent(d_same, NOW + timedelta(seconds=1), 2.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0),
    )
    # Front: (10 - 2) / 1 = 8, then 8 / 2 = 4.
    front_bar = policy.derive((_bar(d_before, close=10.0),), same_day_pair, 'front')[0]
    assert front_bar.close == 4.0
    # Back: invert in exact reverse order -> 4 * 2 = 8, then 8 + 2 = 10.
    back_bar = policy.derive((_bar(d_after, close=front_bar.close),), same_day_pair, 'back')[0]
    assert back_bar.close == 10.0

    # Complex multi-day + multi-same-day schedule with cash dividends, bonus shares, and rights allotment.
    events = (
        DividendEvent(d_same, NOW, 1.15, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0),
        DividendEvent(d_same, NOW + timedelta(seconds=1), 1.5, 0.0, 0.3, 0.2, 0.0, 0.0, 0.0),
        DividendEvent(d_same, NOW + timedelta(seconds=2), 1.08, 0.25, 0.0, 0.0, 0.2, 6.5, 0.0),
        DividendEvent(d_later, NOW + timedelta(seconds=3), 1.3, 1.1, 0.1, 0.0, 0.1, 5.0, 0.0),
        DividendEvent(d_later, NOW + timedelta(seconds=4), 1.4, 0.0, 0.0, 0.4, 0.0, 0.0, 0.0),
    )
    sample_before = _bar(d_before, close=25.75, open=None)
    for front_mode, back_mode in (('front', 'back'), ('front_ratio', 'back_ratio')):
        fwd = policy.derive((sample_before,), events, front_mode)[0]
        as_after = replace(fwd, trade_date=d_after)
        roundtrip = policy.derive((as_after,), events, back_mode)[0]
        for name in PRICE_FIELDS:
            orig = getattr(sample_before, name)
            got = getattr(roundtrip, name)
            if orig is None:
                assert got is None
            else:
                assert math.isclose(got, orig, rel_tol=1e-12, abs_tol=1e-12)

        # Symmetrically: front(back(x)) == x
        sample_after = _bar(d_after, close=17.25, low=None)
        bwd = policy.derive((sample_after,), events, back_mode)[0]
        as_before = replace(bwd, trade_date=d_before)
        roundtrip_rev = policy.derive((as_before,), events, front_mode)[0]
        for name in PRICE_FIELDS:
            orig = getattr(sample_after, name)
            got = getattr(roundtrip_rev, name)
            if orig is None:
                assert got is None
            else:
                assert math.isclose(got, orig, rel_tol=1e-12, abs_tol=1e-12)


def test_adjustment_midnight_bounds_and_non_finite_rejection():
    policy = AdjustmentPolicy()

    # midnight(date.min) raises ValueError cleanly (never OverflowError)
    with pytest.raises(ValueError):
        midnight(date.min)
    m_min_plus_1 = midnight(date.min + DAY)
    assert m_min_plus_1 == datetime(1, 1, 1, 16, 0, 0, tzinfo=timezone.utc)
    m_max = midnight(date.max)
    assert m_max == datetime(9999, 12, 30, 16, 0, 0, tzinfo=timezone.utc)

    d1, d2 = BASE_DAY, BASE_DAY + DAY

    # Overflow during derivation raises UnsupportedDerivation (a ValueError subclass)
    huge_bar = _bar(d2, close=1e308, open=1e308, high=1e308, low=1e308, previous_close=1e308)
    big_ratio_event = DividendEvent(d1, NOW, 10.0, 0.0, 9.0, 0.0, 0.0, 0.0, 0.0)
    for mode in ('back', 'back_ratio'):
        with pytest.raises(UnsupportedDerivation, match='non-finite'):
            policy.derive((huge_bar,), (big_ratio_event,), mode)

    tiny_event = DividendEvent(d2, NOW, 1e-10, 0.0, -0.9999999999, 0.0, 0.0, 0.0, 0.0)
    huge_before = _bar(d1, close=1e308, open=1e308, high=1e308, low=1e308, previous_close=1e308)
    for mode in ('front', 'front_ratio'):
        with pytest.raises(UnsupportedDerivation, match='non-finite'):
            policy.derive((huge_before,), (tiny_event,), mode)

    # Non-finite offset (allotment_price * allotment_quantity overflow or NaN interest)
    bad_offset_events = (
        DividendEvent(d2, NOW, 1.1, float('nan'), 0.0, 0.0, 0.0, 0.0, 0.0),
        DividendEvent(d2, NOW, 1.1, float('inf'), 0.0, 0.0, 0.0, 0.0, 0.0),
        DividendEvent(d2, NOW, 1.1, 0.0, 0.0, 0.0, 1e200, 1e200, 0.0),
    )
    for ev in bad_offset_events:
        with pytest.raises(UnsupportedDerivation, match='invalid event factor'):
            policy.derive((_bar(d1),), (ev,), 'front')

    # Non-finite input bar prices rejected even when no events apply to the bar
    for bad_val in (float('nan'), float('inf'), float('-inf')):
        nan_bar = _bar(d2, close=bad_val)
        for mode in ('front', 'back', 'front_ratio', 'back_ratio'):
            with pytest.raises(UnsupportedDerivation, match='non-finite'):
                policy.derive((nan_bar,), (), mode)
            with pytest.raises(UnsupportedDerivation, match='non-finite'):
                policy.derive((nan_bar,), (big_ratio_event,), mode)


