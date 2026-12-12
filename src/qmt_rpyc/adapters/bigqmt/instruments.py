"""Instrument records preserve missing source facts instead of deriving them."""
from datetime import date
from concurrent.futures import ThreadPoolExecutor
import logging
from typing import Callable, Mapping, Optional, Protocol, Sequence, Tuple

from qmt_rpyc.adapters.errors import ItemFailure, ProviderError
from qmt_rpyc.contracts.common import BatchResult, CachedCodesRequest, CodesRequest, RefreshRequest
from qmt_rpyc.contracts.instruments import Instrument, TradingReference
from qmt_rpyc.contracts.options import ExpiryDatesRequest
from qmt_rpyc.market_time import market_today
from . import conversions as v
from .options import OptionsAdapter

logger = logging.getLogger(__name__)

# Field names observed in get_instrumentdetail's all-null response for a missing code.
_NULL_INSTRUMENT_FIELDS = frozenset((
    'CreateDate', 'DownStopPrice', 'ExchangeCode', 'ExchangeID', 'ExpireDate',
    'FloatVolume', 'FloatVolumn', 'HSGTFlag', 'InstrumentID', 'InstrumentName',
    'InstrumentStatus', 'IsRecent', 'IsTrading', 'LastVolume', 'LongMarginRatio',
    'MainContract', 'OpenDate', 'PreClose', 'PriceTick', 'ProductID', 'ProductName',
    'RzrkCode', 'SettlementPrice', 'ShortMarginRatio', 'TotalVolume', 'TotalVolumn',
    'TradingDay', 'UniCode', 'UpStopPrice', 'VolumeMultiple',
))


def _missing_instrument(row: object) -> bool:
    if row is None or row == {}:
        return True
    return (isinstance(row, Mapping) and row.get('InstrumentID') is None
            and _NULL_INSTRUMENT_FIELDS.issubset(row)
            and all(value is None for value in row.values()))


class InstrumentReader(Protocol):
    def get_instrument_detail(self, code: str) -> Optional[Mapping]: ...
    def get_option_detail(self, code: str) -> Optional[Mapping]: ...
    def get_option_codes(self, underlying: str) -> Sequence[str]: ...
    def get_option_details(self, codes: Sequence[str]) -> Mapping: ...
    def get_option_underlying_map(self) -> Mapping: ...


class InstrumentsAdapter:
    def __init__(self, reader: InstrumentReader, workers: int = 8,
                 market_date: Callable[[], date] = market_today, options=None):
        self.reader, self.workers, self.market_date = reader, workers, market_date
        self.options = options if options is not None else OptionsAdapter(reader, workers, market_date)

    def list_option_underlyings(self, request: RefreshRequest) -> Tuple[str, ...]:
        return self._load_underlyings()

    def _load_underlyings(self):
        token = self.options.cache_token()
        source = v.read(self.reader.get_option_underlying_map)
        if not isinstance(source, Mapping):
            raise ValueError('all-market option underlying source must be a mapping')
        codes = v.identities(source)
        if not codes:
            if self.options.cache_token() != token:
                raise ProviderError('NOT_CONNECTED', '', 'bridge changed during underlying discovery')
            return ()
        def current(code):
            return bool(self.options.get_expiry_dates(ExpiryDatesRequest(code, refresh=True)).dates)
        with ThreadPoolExecutor(max_workers=min(3, self.workers, len(codes))) as pool:
            available = tuple(pool.map(current, codes))
        if self.options.cache_token() != token:
            raise ProviderError('NOT_CONNECTED', '', 'bridge changed during underlying discovery')
        return tuple(code for code, active in zip(codes, available) if active)

    def get_details(self, request: CachedCodesRequest) -> BatchResult[Instrument]:
        prefetched = {}
        batch_option = getattr(self.reader, 'get_option_details', None)
        if len(request.codes) > 1 and callable(batch_option):
            for offset in range(0, len(request.codes), 16):
                chunk = request.codes[offset:offset + 16]
                try:
                    part = v.envelope(v.read(batch_option, chunk), chunk)
                except ProviderError as exc:
                    if exc.category in ('NOT_CONNECTED', 'API_UNAVAILABLE'):
                        raise
                    logger.warning('BigQMT batch option prefetch failed for chunk', exc_info=True)
                    continue
                except Exception:
                    logger.warning('BigQMT batch option prefetch failed for chunk', exc_info=True)
                    continue
                prefetched.update(part)

        def one(code):
            if code in prefetched:
                option = prefetched[code]
                option_failed = isinstance(option, Mapping) and bool(option.get('_read_error'))
                row = option.get('_instrument') if isinstance(option, Mapping) and '_instrument' in option else None
                if row is None:
                    row = v.read(self.reader.get_instrument_detail, code)
            else:
                row = v.read(self.reader.get_instrument_detail, code)
                option = None
                option_failed = False
            if _missing_instrument(row):
                return None
            v.identity(code, row)
            if option_failed:
                raise ProviderError('SOURCE_ERROR', '', 'option detail read failed')
            delivery = None
            # The deployed general instrument view omits option extension fields.
            # Ask the native option view; do not infer option identity from names.
            if code not in prefetched:
                option = v.read(self.reader.get_option_detail, code)
            if option is not None and option != {}:
                v.identity(code, option)
                if not option.get('OptUndlCode') or not option.get('OptUndlMarket'):
                    raise ValueError('incomplete option identity')
                delivery = v.day(option['EndDelivDate'])
            return dict(source_exchange=row['ExchangeID'], source_instrument_id=row['InstrumentID'],
                name=row['InstrumentName'], created_date=v.source_date(row['CreateDate']),
                listed_date=v.source_date(row['OpenDate']), expiry_date=v.source_date(row['ExpireDate']),
                float_volume=row['FloatVolume'], total_volume=row['TotalVolume'],
                source_volume_multiple=row['VolumeMultiple'], delivery_end_date=delivery)
        return v.batch(request.codes, Instrument, one, self.workers)

    def get_trading_reference(self, request: CodesRequest) -> BatchResult[TradingReference]:
        def one(code):
            row = v.read(self.reader.get_instrument_detail, code)
            if _missing_instrument(row):
                return None
            v.identity(code, row)
            names = {'source_is_trading': 'IsTrading', 'previous_close': 'PreClose',
                'settlement_price': 'SettlementPrice', 'upper_limit': 'UpStopPrice',
                'lower_limit': 'DownStopPrice', 'price_tick': 'PriceTick'}
            if any(row.get(names[name]) is None for name in ('previous_close', 'upper_limit', 'lower_limit', 'price_tick')):
                raise ItemFailure('MISSING_RESULT', 'source lacks required trading-reference fields')
            return {name: row.get(native) for name, native in names.items()}
        return v.batch(request.codes, TradingReference, one, self.workers)
