"""Compiled in-memory strict validators/normalizers equivalent to decode(T, encode(v))."""
import collections.abc
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from functools import lru_cache
from operator import attrgetter
from types import MappingProxyType
from typing import Literal, TypeVar, get_args, get_origin, get_type_hints

from qmt_rpyc.contracts.errors import ProtocolError

from .codec_decoder import compile_decoder
from .codec_primitives import (
    _EMPTY_BINDINGS,
    _NONE_TYPE,
    _OPT_PRIMITIVE_VALIDATORS,
    _UNION_ORIGINS,
    _construct_dataclass,
    _decode_bool,
    _decode_float,
    _decode_int,
    _decode_none,
    _decode_str,
    _resolve_bindings,
    _validate_date,
    _validate_datetime,
    encode,
)


@lru_cache(maxsize=512)
def compile_validator(model_type, bindings=_EMPTY_BINDINGS):
    """Compile and cache an in-memory strict validator/normalizer equivalent to decode(T, encode(v))."""
    if isinstance(model_type, TypeVar):
        bindings_dict = dict(bindings)
        if model_type not in bindings_dict:
            def _unbound(value):
                raise ProtocolError("unbound generic parameter")
            return _unbound
        return compile_validator(bindings_dict[model_type], bindings)
    origin = get_origin(model_type)
    args = get_args(model_type)
    if origin in _UNION_ORIGINS:
        if len(args) == 2 and _NONE_TYPE in args:
            none_first = args[0] is _NONE_TYPE
            inner = args[1] if none_first else args[0]
            if not none_first and inner in _OPT_PRIMITIVE_VALIDATORS:
                return _OPT_PRIMITIVE_VALIDATORS[inner]
            inner_val = compile_validator(inner, bindings)

            def _validate_optional(value, _inner=inner_val, _none_first=none_first):
                if value is None:
                    return None
                try:
                    return _inner(value)
                except (ProtocolError, ValueError, TypeError) as exc:
                    failures = ("expected null", str(exc)) if _none_first else (str(exc), "expected null")
                    raise ProtocolError("no declared union variant matches: " + "; ".join(failures)) from exc

            return _validate_optional
        variant_vals = tuple(compile_validator(candidate, bindings) for candidate in args)
        counts = {}
        concretes = []
        for candidate in args:
            concrete = get_origin(candidate) or candidate
            concretes.append(concrete)
            if is_dataclass(concrete):
                counts[concrete] = counts.get(concrete, 0) + 1
        by_type = {
            concrete: vfn
            for concrete, vfn in zip(concretes, variant_vals)
            if counts.get(concrete) == 1
        }
        fallback_dec = compile_decoder(model_type, bindings)

        def _validate_union(value, _by_type=by_type, _variants=variant_vals, _fallback=fallback_dec):
            target = _by_type.get(type(value))
            if target is not None:
                try:
                    return target(value)
                except (ProtocolError, ValueError, TypeError):
                    pass
            for vfn in _variants:
                try:
                    return vfn(value)
                except (ProtocolError, ValueError, TypeError):
                    pass
            return _fallback(encode(value))

        return _validate_union
    if origin is Literal:
        return compile_decoder(model_type, bindings)
    if model_type is _NONE_TYPE or model_type is None:
        return _decode_none
    if model_type is str:
        return _decode_str
    if model_type is bool:
        return _decode_bool
    if model_type is int:
        return _decode_int
    if model_type is float:
        return _decode_float
    if model_type is date:
        return _validate_date
    if model_type is datetime:
        return _validate_datetime
    if origin is list:
        if len(args) != 1:
            fallback_dec = compile_decoder(model_type, bindings)
            return lambda value, _dec=fallback_dec: _dec(encode(value))
        item_val = compile_validator(args[0], bindings)

        def _validate_list(value, _val=item_val):
            if not isinstance(value, (list, tuple)):
                raise ProtocolError("expected JSON array")
            return [_val(item) for item in value]

        return _validate_list
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            item_val = compile_validator(args[0], bindings)

            def _validate_var_tuple(value, _val=item_val):
                kind = type(value)
                if kind is tuple:
                    changed = False
                    out = []
                    append = out.append
                    for item in value:
                        nv = _val(item)
                        if nv is not item:
                            changed = True
                        append(nv)
                    return tuple(out) if changed else value
                if isinstance(value, (list, tuple)):
                    return tuple(_val(item) for item in value)
                raise ProtocolError("expected JSON array")

            return _validate_var_tuple
        item_vals = tuple(compile_validator(t, bindings) for t in args)
        expected_len = len(item_vals)

        def _validate_fixed_tuple(value, _vals=item_vals, _len=expected_len, _zip=zip):
            if not isinstance(value, (list, tuple)):
                raise ProtocolError("expected JSON array")
            if len(value) != _len:
                raise ProtocolError("fixed tuple length mismatch")
            if type(value) is tuple:
                changed = False
                out = []
                append = out.append
                for fn, item in _zip(_vals, value):
                    nv = fn(item)
                    if nv is not item:
                        changed = True
                    append(nv)
                return tuple(out) if changed else value
            return tuple(fn(item) for fn, item in _zip(_vals, value))

        return _validate_fixed_tuple
    if origin in (dict, collections.abc.Mapping):
        key_val = compile_validator(args[0], bindings)
        val_val = compile_validator(args[1], bindings)

        def _validate_mapping(value, _kval=key_val, _vval=val_val):
            if not isinstance(value, collections.abc.Mapping):
                raise ProtocolError("expected JSON object")
            if type(value) is MappingProxyType:
                changed = False
                out = {}
                for k, v in value.items():
                    if type(k) is not str:
                        raise ProtocolError("object keys must be strings")
                    nk = _kval(k)
                    nv = _vval(v)
                    if nk is not k or nv is not v:
                        changed = True
                    out[nk] = nv
                return MappingProxyType(out) if changed else value
            out = {}
            for k, v in value.items():
                if type(k) is not str:
                    raise ProtocolError("object keys must be strings")
                out[_kval(k)] = _vval(v)
            return MappingProxyType(out)

        return _validate_mapping
    concrete = origin or model_type
    if is_dataclass(concrete):
        nested_key = _resolve_bindings(concrete, args, bindings)
        field_list = fields(concrete)
        hints = get_type_hints(concrete)
        cls_name = concrete.__name__
        fallback_dec = compile_decoder(model_type, bindings)
        all_init = all(f.init for f in field_list)
        if not field_list:
            return lambda value, _cls=concrete, _fb=fallback_dec: value if type(value) is _cls else _fb(encode(value))
        field_names = tuple(f.name for f in field_list)
        field_vals = tuple(compile_validator(hints[f.name], nested_key) for f in field_list)
        if len(field_list) == 1:
            getter0 = attrgetter(field_names[0])
            val0 = field_vals[0]

            def _validate_dc_1(
                value, _cls=concrete, _name=cls_name, _g0=getter0, _v0=val0, _init=all_init, _fb=fallback_dec
            ):
                if type(value) is not _cls:
                    return _fb(encode(value))
                v0 = _g0(value)
                nv0 = _v0(v0)
                if nv0 is v0:
                    return value
                if not _init:
                    return _fb(encode(value))
                return _construct_dataclass(_cls, _name, (nv0,))

            return _validate_dc_1
        getter = attrgetter(*field_names)

        def _validate_dc_n(
            value, _cls=concrete, _name=cls_name, _getter=getter, _vals=field_vals, _zip=zip, _init=all_init, _fb=fallback_dec
        ):
            if type(value) is not _cls:
                return _fb(encode(value))
            changed = False
            out = []
            append = out.append
            for fn, item in _zip(_vals, _getter(value)):
                nv = fn(item)
                if nv is not item:
                    changed = True
                append(nv)
            if not changed:
                return value
            if not _init:
                return _fb(encode(value))
            return _construct_dataclass(_cls, _name, out)

        return _validate_dc_n
    fallback_dec = compile_decoder(model_type, bindings)
    return lambda value, _dec=fallback_dec: _dec(encode(value))


def validate(model_type, value):
    """Validate and normalize an in-memory value against model_type."""
    return compile_validator(model_type)(value)
