"""Public simplification must preserve native passorder positional conventions."""
import pytest

from qmt_rpyc.contracts.trading import OrderRequest
from tests.fixtures import service
from tests.test_service import invoke


@pytest.mark.parametrize('pricing,price,native_price', [('LIMIT', .1, 11), ('LATEST_PRICE', 4.2, 5)])
@pytest.mark.parametrize('side,native_side', [('BUY', 23), ('SELL', 24)])
def test_removed_strategy_slot_does_not_shift_native_remark(service, pricing, price, native_price, side, native_side):
    calls = []
    original = service._synthetic_api['passorder']

    def capture(*args):
        calls.append(args)
        return original(*args)

    service._synthetic_api['passorder'] = capture
    adapter = service._dispatcher.providers.trading
    result = adapter.submit_order(OrderRequest('ACC1', '510300.SH', side, 100, pricing, price, 'unique-ref'))
    assert result.status == 'submitted'
    assert calls[0][:10] == (native_side, 1101, 'ACC1', '510300.SH', native_price, price, 100, '', 2, 'unique-ref')


def test_obsolete_strategy_argument_is_rejected_before_bridge(invoke, service, monkeypatch):
    monkeypatch.setitem(service._synthetic_api, 'passorder',
                        lambda *a, **kw: pytest.fail('obsolete request reached bridge'))
    result = invoke('trading.submit_order', account='ACC1', instrument='510300.SH',
                    side='BUY', quantity=100, pricing='LIMIT', price=.1, strategy_name='old')
    assert result['error']['error_type'] == 'INVALID_ARGUMENTS'
    assert result['error']['outcome'] == 'not_executed'
