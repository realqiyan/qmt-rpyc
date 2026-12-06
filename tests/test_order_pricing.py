"""Pricing semantics at model, socket, dispatch and bridge boundaries; no live orders."""
import pytest

from qmt_rpyc import QmtClient
from qmt_rpyc.contracts.trading import OrderRequest
from tests.fixtures import service
from tests.test_integration import mock_server
from tests.test_service import invoke

MODES = [('LIMIT', 0.01), ('LATEST_PRICE', None),
         ('LATEST_PRICE', 0), ('LATEST_PRICE', 4.131)]


@pytest.mark.parametrize('pricing,price', MODES)
@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_pricing_survives_socket_submission_and_query(mock_server, pricing, price, side):
    with QmtClient.connect('127.0.0.1', port=mock_server.port) as client:
        submitted = client.trading.submit_order('ACC1', '510300.SH', side, 100,
            pricing=pricing, price=price, correlation_ref='pricing-test')
        order = next(o for o in client.trading.list_orders('ACC1') if o.order_id == submitted.order_id)
        assert order.pricing == 'UNKNOWN'
        assert order.submitted_price == (price if price is not None else 0)
        assert order.side == side and order.requested_quantity == 100
        assert order.correlation_ref == 'pricing-test'


@pytest.mark.parametrize('pricing,price', [
    ('LIMIT', None), ('LIMIT', 0), ('LIMIT', -1), ('LIMIT', True),
    ('LIMIT', float('nan')), ('LIMIT', float('inf')), ('LIMIT', '0.01'), ('LIMIT', 10 ** 400),
    ('LATEST_PRICE', -1), ('LATEST_PRICE', True), ('LATEST_PRICE', '4.131'),
    ('LATEST_PRICE', float('nan')), ('LATEST_PRICE', float('inf')), ('LATEST_PRICE', 10 ** 400),
    ('MARKET_PEER_PRICE_FIRST', 0.01), ('MARKET_MINE_PRICE_FIRST', 0),
    ('UNKNOWN', None), ('FIX_PRICE', 0.01),
])
def test_model_rejects_ambiguous_pricing(pricing, price):
    with pytest.raises(ValueError):
        OrderRequest('ACC1', '510300.SH', 'BUY', 100, pricing, price)


@pytest.mark.parametrize('extra', [
    {'price': 0.01}, {'pricing': 'LIMIT'}, {'pricing': 'LIMIT', 'price': 0},
    {'pricing': 'LATEST_PRICE', 'price': -1},
    {'pricing': 'MARKET_PEER_PRICE_FIRST', 'price': 0},
    {'pricing': 'MARKET_MINE_PRICE_FIRST', 'price': 0.01},
    {'pricing': 'UNKNOWN'},
])
def test_invalid_wire_pricing_never_reaches_bridge(invoke, service, monkeypatch, extra):
    monkeypatch.setitem(service._synthetic_api, 'passorder',
                        lambda *a, **kw: pytest.fail('bridge called'))
    response = invoke('trading.submit_order', account='ACC1', instrument='510300.SH',
                      side='BUY', quantity=100, **extra)
    assert response['error']['error_type'] == 'INVALID_ARGUMENTS'
    assert response['error']['outcome'] == 'not_executed'


@pytest.mark.parametrize('side,source_side', [('BUY', 23), ('SELL', 24)])
def test_latest_price_preserves_native_passorder_arguments(service, side, source_side):
    calls = []
    original = service._synthetic_api['passorder']

    def capture(*args):
        calls.append(args)
        return original(*args)

    service._synthetic_api['passorder'] = capture
    adapter = service._dispatcher.providers.trading
    result = adapter.submit_order(OrderRequest(
        'ACC1', '510300.SH', side, 100, 'LATEST_PRICE', 4.131, 'ref'))
    assert result.status == 'submitted'
    assert calls[0][:10] == (source_side, 1101, 'ACC1', '510300.SH', 5, 4.131, 100, '', 2, 'ref')
