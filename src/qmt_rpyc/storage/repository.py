"""SQLite business tables and atomic coverage updates. No SDK calls here."""
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from functools import cached_property
from operator import attrgetter
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Optional, Union, get_args, get_origin, get_type_hints
import logging
import sqlite3
import threading
import uuid
import weakref

from qmt_rpyc.contracts import financials
from qmt_rpyc.contracts.instruments import Instrument
from qmt_rpyc.contracts.market import DailyBar
from qmt_rpyc.contracts.options import OptionContract
from qmt_rpyc.contracts.reference import DividendEvent
from qmt_rpyc.transport import codec

from .coverage import covered_suffix

logger = logging.getLogger(__name__)
SCHEMA_VERSION = 1
_POOL_MAX = 16
_SQLITE_IN_CHUNK = 500


def _unwrap_hint(hint):
    if get_origin(hint) is Union:
        args = tuple(arg for arg in get_args(hint) if arg is not type(None))
        hint = args[0] if len(args) == 1 else hint
    if get_origin(hint) is Literal:
        hint = type(get_args(hint)[0])
    return hint


def _encode_opt_date(value):
    return None if value is None else value.isoformat()


def _encode_opt_datetime(value):
    return None if value is None else value.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _safe_close(conn):
    try:
        conn.close()
    except sqlite3.Error:
        pass


def _close_pool(pool, lock):
    with lock:
        conns = list(pool)
        pool.clear()
    for conn in conns:
        _safe_close(conn)


@dataclass(frozen=True)
class Dataset:
    table: str
    model: object
    date_field: str = ''

    @cached_property
    def types(self):
        hints = get_type_hints(self.model) if is_dataclass(self.model) else {'value': self.model}
        result = {}
        for name, hint in hints.items():
            hint = _unwrap_hint(hint)
            result[name] = 'INTEGER' if hint in (int, bool) else 'REAL' if hint is float else (
                'TEXT' if hint in (str, date, datetime) else 'JSON')
        return MappingProxyType(result)

    @cached_property
    def columns(self):
        return tuple(f.name for f in fields(self.model)) if is_dataclass(self.model) else ('value',)

    @cached_property
    def quoted_columns(self):
        return ','.join('"' + col + '"' for col in self.columns)

    @cached_property
    def select_sql(self):
        return ('SELECT ' + self.quoted_columns + ',updated_at FROM ' + self.table +
                ' WHERE source_scope=? AND entity=? AND basis=? AND day BETWEEN ? AND ?')

    @cached_property
    def insert_sql(self):
        placeholders = ','.join('?' for _ in range(7 + len(self.columns)))
        return ('INSERT OR REPLACE INTO ' + self.table +
                ' (source_scope,entity,basis,day,position,generation,updated_at,' +
                self.quoted_columns + ') VALUES (' + placeholders + ')')

    @cached_property
    def row_decoder(self):
        if not is_dataclass(self.model):
            val_dec = codec.compile_decoder(self.model)
            if self.types['value'] == 'JSON':
                return lambda record, _dec=val_dec, _loads=codec.loads: _dec(
                    _loads(record[0]) if record[0] is not None else None)
            return lambda record, _dec=val_dec: _dec(record[0])
        hints = get_type_hints(self.model)
        col_decs = []
        for f in fields(self.model):
            col_dec = codec.compile_decoder(hints[f.name])
            if self.types[f.name] == 'JSON':
                col_decs.append(
                    lambda value, _dec=col_dec, _loads=codec.loads: _dec(
                        _loads(value) if value is not None else None))
            else:
                col_decs.append(col_dec)
        col_decs = tuple(col_decs)
        cls = self.model
        cls_name = cls.__name__

        def _decode_row(record, _cls=cls, _name=cls_name, _decs=col_decs, _zip=zip):
            vals = [dec(val) for dec, val in _zip(_decs, record)]
            try:
                return _cls(*vals)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise codec.ProtocolError(_name + ': ' + str(exc)) from exc

        return _decode_row

    @cached_property
    def row_encoder(self):
        validator = codec.compile_validator(self.model)
        if not is_dataclass(self.model):
            col_type = self.types['value']
            unwrapped = _unwrap_hint(self.model)
            if col_type == 'JSON':
                conv = codec.dumps
            elif unwrapped is date:
                conv = _encode_opt_date
            elif unwrapped is datetime:
                conv = _encode_opt_datetime
            elif unwrapped in (str, int, float, bool):
                conv = None
            else:
                conv = codec.encode
            if conv is None:
                return lambda row, _val=validator: (lambda v: (v, (v,)))(_val(row))
            return lambda row, _val=validator, _conv=conv: (lambda v: (v, (_conv(v),)))(_val(row))
        hints = get_type_hints(self.model)
        col_names = self.columns
        converters = []
        for name in col_names:
            col_type = self.types[name]
            unwrapped = _unwrap_hint(hints[name])
            if col_type == 'JSON':
                converters.append(codec.dumps)
            elif unwrapped is date:
                converters.append(_encode_opt_date)
            elif unwrapped is datetime:
                converters.append(_encode_opt_datetime)
            elif unwrapped in (str, int, float, bool):
                converters.append(None)
            else:
                converters.append(codec.encode)
        converters = tuple(converters)
        if len(col_names) == 1:
            getter0 = attrgetter(col_names[0])
            conv0 = converters[0]

            def _encode_1(row, _val=validator, _getter0=getter0, _conv0=conv0):
                valid = _val(row)
                v0 = _getter0(valid)
                return valid, (v0 if _conv0 is None else _conv0(v0),)

            return _encode_1
        getter = attrgetter(*col_names)

        def _encode_n(row, _val=validator, _getter=getter, _convs=converters, _zip=zip):
            valid = _val(row)
            raw = _getter(valid)
            return valid, tuple(val if conv is None else conv(val) for conv, val in _zip(_convs, raw))

        return _encode_n


DATASETS = {
    'daily_bars': Dataset('daily_bars', DailyBar, 'trade_date'),
    'instruments': Dataset('instruments', Instrument),
    'option_contracts': Dataset('option_contracts', OptionContract),
    'option_underlyings': Dataset('option_underlyings', str),
    'option_expiry_dates': Dataset('option_expiry_dates', date),
    'trading_dates': Dataset('trading_dates', date),
    'dividend_events': Dataset('dividend_events', DividendEvent, 'event_date'),
    'Balance': Dataset('financial_balance', financials.BalanceRecord),
    'Income': Dataset('financial_income', financials.IncomeRecord),
    'CashFlow': Dataset('financial_cashflow', financials.CashFlowRecord),
    'Capital': Dataset('financial_capital', financials.CapitalRecord),
    'PershareIndex': Dataset('financial_pershare', financials.PershareIndexRecord),
}


@dataclass(frozen=True)
class Partition:
    dataset: str
    entity: str
    basis: str = ''


@dataclass(frozen=True)
class Write:
    partition: Partition
    rows: tuple
    start: date
    end: date
    reusable: bool
    updated: datetime
    state: str = ''
    invalidate_financial: bool = False
    coverage_end: Optional[date] = None
    preserve_coverage: bool = False


@dataclass(frozen=True)
class Snapshot:
    rows: tuple
    coverage: tuple
    state_updated: Optional[datetime] = None
    expired: bool = False


def instant(text):
    return datetime.fromisoformat(text)


def ordinal(value):
    return date.fromordinal(value)


class Repository:
    def __init__(self, path, scope, timeout=5):
        self.path, self.scope, self.timeout = Path(path), scope, timeout
        self._init_lock = threading.Lock()
        self._initialized = False
        self._status_lock = threading.Lock()
        self._error = None
        self.read_failures = self.write_failures = 0
        self._pool_lock = threading.Lock()
        self._pool = []
        self._closed = False
        self._finalizer = weakref.finalize(self, _close_pool, self._pool, self._pool_lock)
        self._prepare()

    def close(self):
        with self._pool_lock:
            self._closed = True
            conns = list(self._pool)
            self._pool.clear()
        for conn in conns:
            _safe_close(conn)

    def health(self):
        with self._status_lock:
            return dict(enabled=True, degraded=self._error is not None, error=self._error,
                        read_failures=self.read_failures, write_failures=self.write_failures)

    def statistics(self):
        """Count this source's business rows on demand. File sizes cover all sources."""
        if not self._initialized:
            return dict(available=False)
        try:
            database_bytes = self.path.stat().st_size
            with self.connection() as db:
                db.execute('BEGIN')
                rows = {
                    name: db.execute('SELECT COUNT(*) FROM ' + dataset.table + ' WHERE source_scope=?',
                                     (self.scope,)).fetchone()[0]
                    for name, dataset in DATASETS.items()
                }
                try:
                    wal_bytes = Path(str(self.path) + '-wal').stat().st_size
                except FileNotFoundError:
                    wal_bytes = 0
            return dict(available=True, database_bytes=database_bytes, wal_bytes=wal_bytes, rows=rows)
        except (OSError, sqlite3.Error):
            return dict(available=False)

    def _failure(self, kind):
        logger.exception('Persistent data %s failed; preserving database', kind)
        with self._status_lock:
            self._error = 'persistent data ' + kind + ' failed'
            if kind == 'read':
                self.read_failures += 1
            else:
                self.write_failures += 1

    def _acquire(self):
        with self._pool_lock:
            if self._pool and not self._closed:
                return self._pool.pop()
        conn = sqlite3.connect(str(self.path), timeout=self.timeout, check_same_thread=False)
        try:
            conn.execute('PRAGMA foreign_keys=ON')
        except sqlite3.Error:
            _safe_close(conn)
            raise
        return conn

    def _release(self, conn):
        with self._pool_lock:
            if not self._closed and self._initialized and len(self._pool) < _POOL_MAX:
                self._pool.append(conn)
                return
        _safe_close(conn)

    @contextmanager
    def connection(self):
        conn = self._acquire()
        broken = False
        try:
            yield conn
        except sqlite3.Error:
            broken = True
            raise
        finally:
            if broken:
                _safe_close(conn)
            else:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except sqlite3.Error:
                    _safe_close(conn)
                else:
                    self._release(conn)

    def _prepare(self):
        if self._initialized:
            return True
        try:
            with self._init_lock:
                if self._initialized:
                    return True
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.connection() as db:
                    # Refuse unknown versions; never delete or recreate a damaged database.
                    db.execute('PRAGMA journal_mode=WAL')
                    version = db.execute('PRAGMA user_version').fetchone()[0]
                    if version not in (0, SCHEMA_VERSION):
                        raise ValueError('unsupported persistent data schema version')
                    with db:
                        db.execute('CREATE TABLE IF NOT EXISTS schema_meta (version INTEGER NOT NULL)')
                        if version == 0:
                            db.execute('INSERT INTO schema_meta VALUES (?)', (SCHEMA_VERSION,))
                        for dataset in DATASETS.values():
                            columns = ', '.join('"' + name + '" ' + kind for name, kind in dataset.types.items())
                            db.execute('CREATE TABLE IF NOT EXISTS ' + dataset.table + ' ('
                                'source_scope TEXT NOT NULL, entity TEXT NOT NULL, basis TEXT NOT NULL, '
                                'day INTEGER NOT NULL, position INTEGER NOT NULL, generation TEXT NOT NULL, '
                                'updated_at TEXT NOT NULL, ' + columns + ', '
                                'PRIMARY KEY(source_scope, entity, basis, day, position))')
                        db.execute('CREATE TABLE IF NOT EXISTS cache_coverage ('
                            'source_scope TEXT NOT NULL, dataset TEXT NOT NULL, entity TEXT NOT NULL, basis TEXT NOT NULL, '
                            'start_day INTEGER NOT NULL, end_day INTEGER NOT NULL, reusable INTEGER NOT NULL, '
                            'generation TEXT NOT NULL, updated_at TEXT NOT NULL)')
                        db.execute('CREATE INDEX IF NOT EXISTS coverage_partition ON cache_coverage '
                                   '(source_scope,dataset,entity,basis,start_day,end_day)')
                        db.execute('CREATE TABLE IF NOT EXISTS cache_state ('
                            'source_scope TEXT NOT NULL, dataset TEXT NOT NULL, entity TEXT NOT NULL, basis TEXT NOT NULL, '
                            'state TEXT NOT NULL, updated_at TEXT NOT NULL, generation TEXT NOT NULL, '
                            'PRIMARY KEY(source_scope,dataset,entity,basis,state))')
                        db.execute('PRAGMA user_version=' + str(SCHEMA_VERSION))
                self._initialized = True
                return True
        except (sqlite3.Error, OSError, ValueError):
            self._failure('read')
            return False

    def _key(self, partition):
        return self.scope, partition.dataset, partition.entity, partition.basis

    def read(self, partition, start, end, policy, now, state='', state_policy=None, count=None):
        """Counted bars and sessions require a fresh, contiguous suffix.

        An open count end reads through the latest proof, before the live tail.
        Range reads still include observations for callers inspecting a snapshot.
        """
        if not self._prepare():
            return None
        dataset = DATASETS[partition.dataset]
        decode_row = dataset.row_decoder
        try:
            with self.connection() as db:
                db.execute('BEGIN')
                valid_cache = {}

                def is_valid(ts):
                    cached = valid_cache.get(ts)
                    if cached is None:
                        cached = policy.valid(instant(ts), now)
                        valid_cache[ts] = cached
                    return cached

                raw_coverage = db.execute(
                    'SELECT start_day,end_day,updated_at FROM cache_coverage '
                    'WHERE source_scope=? AND dataset=? AND entity=? AND basis=? AND reusable=1',
                    self._key(partition),
                ).fetchall()
                coverage = tuple((ordinal(a), ordinal(b)) for a, b, t in raw_coverage if is_valid(t))
                expired = len(coverage) < len(raw_coverage) and any(
                    b >= start.toordinal() and (end is None or a <= end.toordinal()) and not is_valid(ts)
                    for a, b, ts in raw_coverage)
                key = (self.scope, partition.entity, partition.basis)
                if count is not None:
                    if end is None:
                        end = max((hi for _, hi in coverage), default=None)
                    suffix = covered_suffix(end, coverage) if end is not None else None
                    if suffix is None:
                        return Snapshot((), coverage, expired=expired)
                    start = max(start, suffix)
                    # These datasets have at most one row per day. The span
                    # also bounds a caller's arbitrary-size integer for SQLite.
                    limit = min(count, (end - start).days + 1)
                    records = db.execute(
                        dataset.select_sql + ' ORDER BY day DESC,position DESC LIMIT ?',
                        key + (start.toordinal(), end.toordinal(), limit),
                    ).fetchall()
                    records.reverse()
                else:
                    records = db.execute(
                        dataset.select_sql + ' ORDER BY day,position',
                        key + (start.toordinal(), end.toordinal()),
                    ).fetchall()
                rows = [decode_row(record) for record in records if is_valid(record[-1])]
                updated = None
                if state:
                    value = db.execute(
                        'SELECT updated_at FROM cache_state WHERE source_scope=? AND dataset=? '
                        'AND entity=? AND basis=? AND state=?',
                        self._key(partition) + (state,),
                    ).fetchone()
                    if value and is_valid(value[0]):
                        ts_dt = instant(value[0])
                        if state_policy is None or state_policy.valid(ts_dt, now):
                            updated = ts_dt
                    expired = value is not None and updated is None
                return Snapshot(tuple(rows), coverage, updated, expired)
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, codec.ProtocolError):
            self._failure('read')
            return None

    def read_many(self, dataset_name, entities, basis, start, end, policy, now, state='', state_policy=None):
        if not self._prepare():
            return None
        if not entities:
            return {}
        dataset = DATASETS[dataset_name]
        decode_row = dataset.row_decoder
        unique_entities = tuple(dict.fromkeys(entities))
        start_ord, end_ord = start.toordinal(), end.toordinal()
        try:
            with self.connection() as db:
                db.execute('BEGIN')
                valid_cache = {}

                def is_valid(ts):
                    cached = valid_cache.get(ts)
                    if cached is None:
                        cached = policy.valid(instant(ts), now)
                        valid_cache[ts] = cached
                    return cached

                coverage_by_entity = {}
                rows_by_entity = {}
                state_by_entity = {}
                expired = set()
                cols_sql = dataset.quoted_columns
                table = dataset.table
                scope = self.scope
                for offset in range(0, len(unique_entities), _SQLITE_IN_CHUNK):
                    chunk = unique_entities[offset:offset + _SQLITE_IN_CHUNK]
                    placeholders = ','.join('?' for _ in chunk)
                    raw_cov = db.execute(
                        'SELECT entity,start_day,end_day,updated_at FROM cache_coverage '
                        'WHERE source_scope=? AND dataset=? AND basis=? AND reusable=1 '
                        'AND entity IN (' + placeholders + ')',
                        (scope, dataset_name, basis) + chunk,
                    ).fetchall()
                    for entity, a, b, ts in raw_cov:
                        if is_valid(ts):
                            coverage_by_entity.setdefault(entity, []).append((ordinal(a), ordinal(b)))
                        elif not state and b >= start_ord and a <= end_ord:
                            expired.add(entity)
                    records = db.execute(
                        'SELECT ' + cols_sql + ',updated_at,entity FROM ' + table +
                        ' WHERE source_scope=? AND basis=? AND day BETWEEN ? AND ? '
                        'AND entity IN (' + placeholders + ') ORDER BY entity,day,position',
                        (scope, basis, start_ord, end_ord) + chunk,
                    ).fetchall()
                    for record in records:
                        if is_valid(record[-2]):
                            rows_by_entity.setdefault(record[-1], []).append(decode_row(record))
                    if state:
                        raw_state = db.execute(
                            'SELECT entity,updated_at FROM cache_state '
                            'WHERE source_scope=? AND dataset=? AND basis=? AND state=? '
                            'AND entity IN (' + placeholders + ')',
                            (scope, dataset_name, basis, state) + chunk,
                        ).fetchall()
                        for entity, ts in raw_state:
                            if is_valid(ts):
                                ts_dt = instant(ts)
                                if state_policy is None or state_policy.valid(ts_dt, now):
                                    state_by_entity[entity] = ts_dt
                            if entity not in state_by_entity:
                                expired.add(entity)
                return {
                    entity: Snapshot(
                        tuple(rows_by_entity.get(entity, ())),
                        tuple(coverage_by_entity.get(entity, ())),
                        state_by_entity.get(entity),
                        entity in expired,
                    )
                    for entity in unique_entities
                }
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, codec.ProtocolError):
            self._failure('read')
            return None

    def write(self, writes):
        if not writes:
            return True
        if not self._prepare():
            return False
        try:
            with self.connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                for write in writes:
                    self._write(db, write)
            return True
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, codec.ProtocolError):
            self._failure('write')
            return False

    def _write(self, db, write):
        p, dataset = write.partition, DATASETS[write.partition.dataset]
        key = self._key(p)
        a, b = write.start.toordinal(), write.end.toordinal()
        cov_end = write.coverage_end if write.coverage_end is not None else write.end
        cov_b = cov_end.toordinal()
        if a > b or cov_b > b:
            raise ValueError('invalid storage interval')
        generation = uuid.uuid4().hex
        updated = write.updated.isoformat()
        if write.invalidate_financial:
            db.execute('DELETE FROM cache_coverage WHERE source_scope=? AND dataset=? AND entity=?', key[:3])
            db.execute('DELETE FROM cache_state WHERE source_scope=? AND dataset=? AND entity=?', key[:3])
        elif not (write.preserve_coverage and not write.reusable):
            clear_b = b if write.reusable else cov_b
            if a <= clear_b:
                # Split overlapping intervals, retaining the ORIGINAL timestamp on both tails.
                previous = db.execute('SELECT rowid,start_day,end_day,reusable,generation,updated_at FROM cache_coverage '
                    'WHERE source_scope=? AND dataset=? AND entity=? AND basis=? AND start_day<=? AND end_day>=?', key + (clear_b, a)).fetchall()
                for rowid, lo, hi, reusable, old_generation, old_updated in previous:
                    db.execute('DELETE FROM cache_coverage WHERE rowid=?', (rowid,))
                    for left, right in ((lo, a - 1), (clear_b + 1, hi)):
                        if left <= right:
                            db.execute('INSERT INTO cache_coverage VALUES (?,?,?,?,?,?,?,?,?)',
                                       key + (left, right, reusable, old_generation, old_updated))
        # Observations invalidate coverage only on explicit refresh; verified replacements remove the range.
        if write.reusable:
            db.execute('DELETE FROM ' + dataset.table + ' WHERE source_scope=? AND entity=? AND basis=? AND day BETWEEN ? AND ?',
                       (self.scope, p.entity, p.basis, a, b))
        if write.rows:
            protected_ranges = ()
            if not write.reusable:
                protected_ranges = db.execute(
                    'SELECT start_day,end_day FROM cache_coverage '
                    'WHERE source_scope=? AND dataset=? AND entity=? AND basis=? AND reusable=1 '
                    'AND start_day<=? AND end_day>=?',
                    key + (b, a),
                ).fetchall()
            encode_row = dataset.row_encoder
            start_d, end_d = write.start, write.end
            date_field = dataset.date_field
            is_date_model = dataset.model is date
            basis_field = 'm_timetag' if p.basis == 'report_time' else 'm_anntime'
            use_basis_field = not is_date_model and not date_field and bool(p.basis)
            positions = {}
            params = []
            append = params.append
            scope, entity, basis = self.scope, p.entity, p.basis
            for row in write.rows:
                row, values = encode_row(row)
                if is_date_model:
                    day = row
                elif date_field:
                    day = getattr(row, date_field)
                elif use_basis_field:
                    day = getattr(row, basis_field)
                else:
                    day = start_d
                if not start_d <= day <= end_d:
                    raise ValueError('row outside storage interval')
                day_ord = day.toordinal()
                if protected_ranges and any(lo <= day_ord <= hi for lo, hi in protected_ranges):
                    continue
                position = positions.get(day, 0)
                positions[day] = position + 1
                append((scope, entity, basis, day_ord, position, generation, updated) + values)
            if params:
                db.executemany(dataset.insert_sql, params)
        if not (write.preserve_coverage and not write.reusable) and a <= cov_b:
            db.execute('INSERT INTO cache_coverage VALUES (?,?,?,?,?,?,?,?,?)', key + (a, cov_b, int(write.reusable), generation, updated))
        if not (write.preserve_coverage and not write.reusable):
            db.execute('DELETE FROM cache_state WHERE source_scope=? AND dataset=? AND entity=? AND basis=?', key)
            if write.state and write.reusable:
                db.execute('INSERT INTO cache_state VALUES (?,?,?,?,?,?,?)', key + (write.state, updated, generation))
