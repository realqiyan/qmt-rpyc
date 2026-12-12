"""Timestamp precision and standard datetime identity across server entry points."""
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from qmt_rpyc.adapters.bigqmt.conversions import instant
from qmt_rpyc.transport.codec import decode, encode


@pytest.mark.parametrize('milliseconds, expected', [
    (1700000000999, '2023-11-14T22:13:20.999000Z'),
    (1700000001000, '2023-11-14T22:13:21.000000Z'),
])
def test_millisecond_boundaries_round_trip(milliseconds, expected):
    value = instant(milliseconds)
    assert type(value) is datetime
    assert value.tzinfo is timezone.utc
    assert encode(value) == expected
    assert decode(datetime, expected) == value


@pytest.mark.parametrize('codec_first', [True, False])
def test_server_keeps_datetime_identity(codec_first):
    root = Path(__file__).parents[1]
    code = '''
import datetime
original = datetime.datetime
if CODEC_FIRST:
    from qmt_rpyc.transport.codec import encode, decode
import qmt_rpyc.server.main
assert datetime.datetime is original
from qmt_rpyc.transport.codec import encode, decode
from qmt_rpyc.adapters.bigqmt.conversions import instant
value = instant(1700000000999)
assert type(value) is original
assert encode(value) == '2023-11-14T22:13:20.999000Z'
assert decode(original, encode(value)) == value
'''.replace('CODEC_FIRST', repr(codec_first))
    subprocess.run([sys.executable, '-c', code], check=True, cwd=root,
                   env={**os.environ, 'PYTHONPATH': str(root / 'src')})


def test_midnight_changes_provider_day_and_cache_validity_at_same_instant(monkeypatch):
    from datetime import date, timedelta

    from qmt_rpyc import market_time
    from qmt_rpyc.adapters.bigqmt.financials import _day
    from qmt_rpyc.storage.policy import Freshness
    from qmt_rpyc.storage.service import QueryTime

    midnight = datetime(2026, 9, 17, 16, tzinfo=timezone.utc)
    before = midnight - timedelta(milliseconds=1)
    daily = Freshness('day')
    for instant, day in ((before, date(2026, 9, 17)), (midnight, date(2026, 9, 18))):
        monkeypatch.setattr(market_time, 'utc_now', lambda: instant)
        assert market_time.market_today() == QueryTime(instant).today == day
        assert _day(round(instant.timestamp() * 1000)) == day
        assert daily.valid(before, instant) == (instant == before)
