"""Shared primitives, encoder, and JSON wire helpers for the strict transport codec."""
import collections.abc
import json
import math
import re
import types
from dataclasses import fields, is_dataclass
from datetime import date, datetime, timezone
from functools import lru_cache, wraps
from operator import attrgetter
from typing import TypeVar, Union

from qmt_rpyc.contracts.errors import ProtocolError

_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z\Z", re.ASCII)
_INSTANT_FULLMATCH = _INSTANT.fullmatch
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z", re.ASCII)
_DATE_FULLMATCH = _DATE.fullmatch
_UTC = timezone.utc
_NONE_TYPE = type(None)
_UNION_TYPE = getattr(types, "UnionType", None)
_UNION_ORIGINS = (Union,) if _UNION_TYPE is None else (Union, _UNION_TYPE)
_ISFINITE = math.isfinite
_DATE_FROMISO = date.fromisoformat
_DATETIME_FROMISO = datetime.fromisoformat
_EMPTY_BINDINGS = frozenset()


@lru_cache(maxsize=512)
def _compile_dataclass_encoder(cls):
    names = tuple(f.name for f in fields(cls))
    if not names:
        return lambda value: {}
    if len(names) == 1:
        name0 = names[0]
        getter0 = attrgetter(name0)

        def _encode_1(value, _encode=encode, _name0=name0, _getter0=getter0):
            return {_name0: _encode(_getter0(value))}

        return _encode_1
    getter = attrgetter(*names)

    def _encode_n(
        value,
        _encode=encode,
        _names=names,
        _getter=getter,
        _zip=zip,
        _isfinite=_ISFINITE,
    ):
        out = {}
        for name, item in _zip(_names, _getter(value)):
            kind = type(item)
            if item is None or kind is str or kind is int or kind is bool:
                out[name] = item
            elif kind is float:
                if not _isfinite(item):
                    raise ProtocolError("non-finite number")
                out[name] = item
            else:
                out[name] = _encode(item)
        return out

    return _encode_n


def encode(value):
    """Materialize public values into JSON primitives, without pickle."""
    kind = type(value)
    if value is None or kind is str or kind is int or kind is bool:
        return value
    if kind is float:
        if not _ISFINITE(value):
            raise ProtocolError("non-finite number")
        return value
    if kind is datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ProtocolError("naive datetime is forbidden")
        return value.astimezone(_UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if kind is date:
        return value.isoformat()
    if kind is tuple or kind is list:
        out = []
        append = out.append
        for item in value:
            item_kind = type(item)
            if item is None or item_kind is str or item_kind is int or item_kind is bool:
                append(item)
            elif item_kind is float:
                if not _ISFINITE(item):
                    raise ProtocolError("non-finite number")
                append(item)
            else:
                append(encode(item))
        return out
    if kind is dict:
        for key in value:
            if type(key) is not str:
                raise ProtocolError("object keys must be strings")
        return {key: encode(item) for key, item in value.items()}
    if is_dataclass(kind) and not isinstance(value, type):
        return _compile_dataclass_encoder(kind)(value)
    if isinstance(value, (list, tuple)):
        return [encode(item) for item in value]
    if isinstance(value, collections.abc.Mapping):
        if any(type(key) is not str for key in value):
            raise ProtocolError("object keys must be strings")
        return {key: encode(item) for key, item in value.items()}
    raise ProtocolError("unsupported public value: " + kind.__name__)


def _decode_none(value):
    if value is not None:
        raise ProtocolError("expected null")
    return None


def _decode_str(value):
    if type(value) is not str:
        raise ProtocolError("expected str")
    return value


def _decode_bool(value):
    if type(value) is not bool:
        raise ProtocolError("expected bool")
    return value


def _decode_int(value):
    if type(value) is not int:
        raise ProtocolError("expected int")
    return value


def _decode_float(value, _isfinite=_ISFINITE):
    kind = type(value)
    if kind is float:
        if not _isfinite(value):
            raise ProtocolError("expected finite number")
        return value
    if kind is int:
        try:
            number = float(value)
        except (OverflowError, ValueError) as exc:
            raise ProtocolError("number outside float range") from exc
        if not _isfinite(number):
            raise ProtocolError("expected finite number")
        return number
    raise ProtocolError("expected finite number")


def _decode_date(value, _match=_DATE_FULLMATCH, _fromiso=_DATE_FROMISO):
    if type(value) is not str or len(value) != 10 or not _match(value):
        raise ProtocolError("expected YYYY-MM-DD date")
    try:
        return _fromiso(value)
    except ValueError as exc:
        raise ProtocolError("invalid calendar date") from exc


def _decode_datetime(value, _match=_INSTANT_FULLMATCH, _fromiso=_DATETIME_FROMISO):
    if type(value) is not str or len(value) != 27 or not _match(value):
        raise ProtocolError("expected UTC instant with six fractional digits")
    try:
        return _fromiso(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ProtocolError("invalid UTC instant") from exc


def _decode_opt_float(value, _isfinite=_ISFINITE):
    if value is None:
        return None
    kind = type(value)
    if kind is float:
        if _isfinite(value):
            return value
        raise ProtocolError("no declared union variant matches: expected finite number; expected null")
    if kind is int:
        try:
            number = float(value)
        except (OverflowError, ValueError) as exc:
            raise ProtocolError("no declared union variant matches: number outside float range; expected null") from exc
        if _isfinite(number):
            return number
        raise ProtocolError("no declared union variant matches: expected finite number; expected null")
    raise ProtocolError("no declared union variant matches: expected finite number; expected null")


def _decode_opt_datetime(value, _match=_INSTANT_FULLMATCH, _fromiso=_DATETIME_FROMISO):
    if value is None:
        return None
    if type(value) is not str or len(value) != 27 or not _match(value):
        raise ProtocolError(
            "no declared union variant matches: expected UTC instant with six fractional digits; expected null"
        )
    try:
        return _fromiso(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ProtocolError("no declared union variant matches: invalid UTC instant; expected null") from exc


def _decode_opt_date(value, _match=_DATE_FULLMATCH, _fromiso=_DATE_FROMISO):
    if value is None:
        return None
    if type(value) is not str or len(value) != 10 or not _match(value):
        raise ProtocolError("no declared union variant matches: expected YYYY-MM-DD date; expected null")
    try:
        return _fromiso(value)
    except ValueError as exc:
        raise ProtocolError("no declared union variant matches: invalid calendar date; expected null") from exc


def _decode_opt_str(value):
    if value is None or type(value) is str:
        return value
    raise ProtocolError("no declared union variant matches: expected str; expected null")


def _decode_opt_int(value):
    if value is None or type(value) is int:
        return value
    raise ProtocolError("no declared union variant matches: expected int; expected null")


def _decode_opt_bool(value):
    if value is None or type(value) is bool:
        return value
    raise ProtocolError("no declared union variant matches: expected bool; expected null")


_OPT_PRIMITIVE_DECODERS = {
    float: _decode_opt_float,
    datetime: _decode_opt_datetime,
    date: _decode_opt_date,
    str: _decode_opt_str,
    int: _decode_opt_int,
    bool: _decode_opt_bool,
}


def _validate_date(value):
    if type(value) is not date:
        raise ProtocolError("expected YYYY-MM-DD date")
    return value


def _validate_datetime(value, _utc=_UTC):
    if type(value) is not datetime:
        raise ProtocolError("expected UTC instant with six fractional digits")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ProtocolError("naive datetime is forbidden")
    return value if value.tzinfo is _utc else value.astimezone(_utc)


def _validate_opt_date(value):
    if value is None or type(value) is date:
        return value
    raise ProtocolError("no declared union variant matches: expected YYYY-MM-DD date; expected null")


def _validate_opt_datetime(value, _utc=_UTC):
    if value is None:
        return None
    if type(value) is not datetime:
        raise ProtocolError(
            "no declared union variant matches: expected UTC instant with six fractional digits; expected null"
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise ProtocolError("naive datetime is forbidden")
    return value if value.tzinfo is _utc else value.astimezone(_utc)


_OPT_PRIMITIVE_VALIDATORS = {
    **_OPT_PRIMITIVE_DECODERS,
    date: _validate_opt_date,
    datetime: _validate_opt_datetime,
}
_PRIMITIVE_DECODERS = {
    None: _decode_none, _NONE_TYPE: _decode_none,
    str: _decode_str, int: _decode_int, float: _decode_float, bool: _decode_bool,
    date: _decode_date, datetime: _decode_datetime,
}
_PRIMITIVE_VALIDATORS = {
    **_PRIMITIVE_DECODERS,
    date: _validate_date, datetime: _validate_datetime,
}


def _cached_compiler(compile_model):
    """A union and its reverse compare equal but may produce different values."""
    @lru_cache(maxsize=512)
    def cached(model_type, bindings, annotation_id, bound_ids):
        # Keeping the annotations alive in the key prevents identity reuse.
        return compile_model(model_type, bindings)

    @wraps(compile_model)
    def compile_cached(model_type, bindings=_EMPTY_BINDINGS):
        bound_ids = frozenset((key, id(value)) for key, value in bindings) if bindings else None
        return cached(model_type, bindings, id(model_type), bound_ids)

    compile_cached.cache_info = cached.cache_info
    compile_cached.cache_clear = cached.cache_clear
    compile_cached.cache_parameters = cached.cache_parameters
    return compile_cached


def _unbound_parameter(value):
    raise ProtocolError("unbound generic parameter")


def _compile_optional(args, bindings, compile_inner, primitives):
    none_first = args[0] is _NONE_TYPE
    inner = args[1] if none_first else args[0]
    if not none_first and inner in primitives:
        return primitives[inner]
    convert = compile_inner(inner, bindings)

    def optional(value):
        if value is None:
            return None
        try:
            return convert(value)
        except (ProtocolError, ValueError, TypeError) as exc:
            failures = ("expected null", str(exc)) if none_first else (str(exc), "expected null")
            raise ProtocolError("no declared union variant matches: " + "; ".join(failures)) from exc

    return optional


def _resolve_bindings(concrete, args, bindings):
    parameters = getattr(concrete, "__parameters__", ())
    if not (parameters and args):
        return bindings
    nested = dict(bindings)
    for parameter, argument in zip(parameters, args):
        nested[parameter] = nested.get(argument, argument) if isinstance(argument, TypeVar) else argument
    return frozenset(nested.items())


def _construct_dataclass(concrete, cls_name, args_out):
    try:
        return concrete(*args_out)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ProtocolError(cls_name + ": " + str(exc)) from exc


def dumps(value):
    return json.dumps(encode(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate JSON key: " + key)
        result[key] = value
    return result


def _constant(value):
    raise ProtocolError("non-finite JSON value: " + value)


def _float(value):
    result = float(value)
    if not _ISFINITE(result):
        raise ProtocolError("JSON number exceeds finite range")
    return result


def loads(payload):
    if type(payload) is not str:
        raise ProtocolError("transport payload must be a JSON string")
    try:
        return json.loads(payload, object_pairs_hook=_object, parse_constant=_constant, parse_float=_float)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ProtocolError("invalid JSON: " + str(exc)) from exc
