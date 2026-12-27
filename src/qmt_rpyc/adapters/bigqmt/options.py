"""Option providers for deployed BigQMT records, independent of xtquant.

The injected reader is implemented by the strategy bridge. These methods run
in the external service; the bridge owns scheduling calls on the QMT thread.
"""
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Callable, Mapping, Optional, Protocol, Sequence

from qmt_rpyc.adapters.errors import ItemFailure, ProviderError
from qmt_rpyc.adapters.interfaces import ContractLookup, OptionCandidate
from qmt_rpyc.contracts.common import (
    BatchResult, CodesRequest, Failure, ItemError, Success, validate_identity,
)
from qmt_rpyc.contracts.options import (
    ExpiryDates, ExpiryDatesRequest, OptionChain, OptionChainRequest, OptionContract,
)
from qmt_rpyc.transport.codec import decode, encode
from qmt_rpyc.market_time import market_today
from . import conversions as v
from .cache import DiscoveryCache

logger = logging.getLogger(__name__)


class OptionReader(Protocol):
    """Explicit, read-only bridge methods; no arbitrary SDK invocation."""

    def get_option_codes(self, underlying: str) -> Sequence[str]: ...
    def get_option_detail(self, code: str) -> Optional[Mapping[str, object]]: ...
    def get_option_details(self, codes: Sequence[str]) -> Mapping: ...
    def get_instrument_detail(self, code: str) -> Optional[Mapping[str, object]]: ...


def _underlying(row):
    code, market = row['OptUndlCode'], row['OptUndlMarket']
    validate_identity(code, 'source underlying')
    validate_identity(market, 'source underlying market')
    return code if '.' in code else code + '.' + market


def _unit(value):
    # The deployed strategy returns OptUnit as float (e.g. 10000.0).
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0 or int(value) != value:
        raise ValueError('option unit must be a positive integer')
    return int(value)


def _contract(code, row, instrument):
    if instrument is None or instrument == {}:
        raise ItemFailure('MISSING_RESULT', 'option name unavailable')
    v.identity(code, instrument)
    value = dict(underlying=_underlying(row), name=instrument['InstrumentName'],
                 option_type=row['optType'], expiry_date=v.day(row['ExpireDate']),
                 strike_price=row['OptExercisePrice'], contract_unit=_unit(row['OptUnit']))
    return decode(OptionContract, encode(value))


class OptionsAdapter:
    def __init__(self, reader: OptionReader, workers: int = 8, market_date: Callable[[], date] = market_today,
                 cache=None, contract_lookup: Optional[ContractLookup] = None):
        if type(workers) is not int or workers < 1:
            raise ValueError('workers must be a positive integer')
        self.reader = reader
        self.workers = workers
        self.market_date = market_date
        self.cache = cache if cache is not None else DiscoveryCache()
        self.contract_lookup = contract_lookup

    def with_contract_lookup(self, lookup: ContractLookup):
        return OptionsAdapter(self.reader, self.workers, self.market_date, self.cache, lookup)

    def invalidate_discovery(self, underlyings, observed, replacing):
        # Discovery can outlive the full terms or succeed without them.
        # Check the actual cached memberships before publishing corrections.
        affected = set(underlyings)

        def conflicts(groups):
            for key, candidates in groups.items():
                owner = key[-1]
                for code, expiry in candidates:
                    current = observed.get(code)
                    if current is not None and current != (owner, expiry):
                        affected.update((owner, current[0]))
            # A complete discovery publishes its own replacement in this flight.
            affected.discard(replacing)
            return [key for key in groups if key[-1] in affected]

        self.cache.discard_matching(conflicts)
        return affected

    def cache_token(self):
        token = getattr(self.reader, 'cache_token', None)
        return token() if token is not None else None

    def _map(self, codes, getter):
        if not codes:
            return ()
        with ThreadPoolExecutor(max_workers=min(self.workers, len(codes))) as pool:
            return tuple(pool.map(getter, codes))

    def get_contract_details(self, r: CodesRequest) -> BatchResult[OptionContract]:
        if not r.codes:
            return BatchResult(())
        grouped = getattr(self.reader, 'get_contract_records', None)
        rows = v.read(grouped, r.codes) if grouped is not None else None
        def one(code):
            try:
                row = rows[code] if rows is not None else v.read(self.reader.get_option_detail, code)
                if isinstance(row, Mapping) and row.get('_read_error') is True:
                    raise ItemFailure('SOURCE_ERROR', 'source option record read failed')
                if row is None or row == {}:
                    raise ItemFailure('NOT_FOUND', 'source returned no option')
                v.identity(code, row)
                instrument = row['_instrument'] if '_instrument' in row else v.read(self.reader.get_instrument_detail, code)
                return Success(code, _contract(code, row, instrument))
            except ProviderError as exc:
                if exc.category in ('NOT_CONNECTED', 'API_UNAVAILABLE'):
                    raise
                logger.warning('BigQMT option read failed for one item', exc_info=True)
                return Failure(code, ItemError('SOURCE_ERROR', 'source item failed'))
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                logger.warning('BigQMT option record failed validation', exc_info=True)
                return Failure(code, ItemError(exc.code if isinstance(exc, ItemFailure) else 'INVALID_RESULT',
                    str(exc) if isinstance(exc, ItemFailure) else 'source item does not satisfy the contract'))
        return BatchResult(self._map(r.codes, one))

    def _candidates(self, underlying, today, refresh=False, *, reload_codes=False):
        token = self.cache_token()

        def check_instance():
            if self.cache_token() != token:
                raise ProviderError('NOT_CONNECTED', '', 'bridge changed during option discovery')

        def read(codes):
            candidates = self._read_candidates(underlying, codes)
            check_instance()
            return candidates

        def load():
            codes = self._option_codes(underlying)
            check_instance()
            if self.contract_lookup is None:
                candidates = read(codes)
            else:
                candidates = self.contract_lookup(underlying, today, codes, refresh, read)
            check_instance()
            return tuple((item.code, item.expiry) for item in candidates if item.expiry >= today)

        value = self.cache.get(('options', token, today, underlying), load,
                               refresh=refresh or reload_codes, warm=True)
        check_instance()
        return value

    def _option_codes(self, underlying):
        codes = v.read(self.reader.get_option_codes, underlying)
        if not isinstance(codes, (list, tuple)):
            raise ValueError('source option codes must be a sequence')
        for code in codes:
            validate_identity(code, 'source option code')
        if len(set(codes)) != len(codes):
            raise ValueError('duplicate option discovery identity')
        if len(codes) > 10000:
            raise ValueError('option discovery exceeds bounded source size')
        return tuple(codes)

    def _read_candidates(self, underlying, codes):
        rows = v.read(self.reader.get_option_details, codes) if codes else {}
        if not isinstance(rows, Mapping) or set(rows) != set(codes):
            raise ValueError('incomplete option discovery result')
        def one(code):
            row = rows[code]
            v.identity(code, row)
            if _underlying(row) != underlying:
                raise ValueError('source option underlying mismatch')
            expiry = v.day(row['ExpireDate'])
            # A bundled record can populate the detail cache without an extra
            # instrument lookup. Discovery itself only requires identity and expiry.
            contract = None
            if self.contract_lookup is not None and '_instrument' in row:
                try:
                    contract = _contract(code, row, row['_instrument'])
                except (ValueError, TypeError, KeyError, OverflowError):
                    logger.debug('Incomplete optional contract for %s', code, exc_info=True)
            return OptionCandidate(code, expiry, contract)
        return self._map(codes, one)

    def has_current_contracts(self, underlying):
        # A directory scan always checks native membership and expiries. It
        # neither joins nor replaces a foreground lookup using persisted terms.
        today = self.market_date()
        rows = self._read_candidates(underlying, self._option_codes(underlying))
        return any(row.expiry >= today for row in rows)

    def get_expiry_dates(self, r: ExpiryDatesRequest) -> ExpiryDates:
        today = self.market_date()
        # A persistent expiry miss needs a fresh membership list, even if a
        # chain is still warm. Only an explicit refresh also bypasses terms.
        candidates = self._candidates(r.underlying, today, refresh=r.refresh,
                                      reload_codes=self.contract_lookup is not None)
        return ExpiryDates(today, tuple(sorted({expiry for _, expiry in candidates})))

    def get_option_chain(self, r: OptionChainRequest) -> OptionChain:
        today = self.market_date()
        if r.expiry_date < today:
            raise ProviderError('INVALID_ARGUMENTS', 'options.get_option_chain', 'past expiry is outside current discovery')
        return OptionChain(today, tuple(sorted(code for code, expiry in self._candidates(r.underlying, today)
                                              if expiry == r.expiry_date)))
