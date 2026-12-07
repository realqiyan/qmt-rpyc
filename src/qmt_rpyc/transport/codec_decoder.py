"""Compiled strict type decoders for JSON transport payloads."""
import collections.abc
from dataclasses import MISSING, fields, is_dataclass
from datetime import date, datetime
from functools import lru_cache
from types import MappingProxyType
from typing import Literal, TypeVar, get_args, get_origin, get_type_hints

from qmt_rpyc.contracts.errors import ProtocolError

from .codec_primitives import (
    _EMPTY_BINDINGS,
    _NONE_TYPE,
    _OPT_PRIMITIVE_DECODERS,
    _UNION_ORIGINS,
    _construct_dataclass,
    _decode_bool,
    _decode_date,
    _decode_datetime,
    _decode_float,
    _decode_int,
    _decode_none,
    _decode_str,
    _resolve_bindings,
)


def _discriminated_union_map(args, bindings):
    """Detect dataclass unions uniquely discriminated by Literal 'status' or 'kind'."""
    concretes = []
    for candidate in args:
        concrete = get_origin(candidate) or candidate
        if not is_dataclass(concrete):
            return None
        concretes.append((candidate, concrete))
    for disc in ("status", "kind"):
        tag_map = {}
        tag_types = set()
        valid = True
        for candidate, concrete in concretes:
            hints = get_type_hints(concrete)
            hint = hints.get(disc)
            if get_origin(hint) is not Literal:
                valid = False
                break
            lit_args = get_args(hint)
            if len(lit_args) != 1:
                valid = False
                break
            tag = lit_args[0]
            pair = (type(tag), tag)
            if pair in tag_map:
                valid = False
                break
            tag_map[pair] = compile_decoder(candidate, bindings)
            tag_types.add(type(tag))
        if valid and len(tag_map) == len(concretes):
            return disc, frozenset(tag_types), tag_map
    return None


@lru_cache(maxsize=512)
def compile_decoder(model_type, bindings=_EMPTY_BINDINGS):
    """Compile and cache a strict decoder closure for a declared type."""
    if isinstance(model_type, TypeVar):
        bindings_dict = dict(bindings)
        if model_type not in bindings_dict:
            def _unbound(value):
                raise ProtocolError("unbound generic parameter")
            return _unbound
        return compile_decoder(bindings_dict[model_type], bindings)
    origin = get_origin(model_type)
    args = get_args(model_type)
    if origin in _UNION_ORIGINS:
        if len(args) == 2 and _NONE_TYPE in args:
            none_first = args[0] is _NONE_TYPE
            inner = args[1] if none_first else args[0]
            if not none_first and inner in _OPT_PRIMITIVE_DECODERS:
                return _OPT_PRIMITIVE_DECODERS[inner]
            inner_dec = compile_decoder(inner, bindings)

            def _decode_optional(value, _inner=inner_dec, _none_first=none_first):
                if value is None:
                    return None
                try:
                    return _inner(value)
                except (ProtocolError, ValueError, TypeError) as exc:
                    failures = ("expected null", str(exc)) if _none_first else (str(exc), "expected null")
                    raise ProtocolError("no declared union variant matches: " + "; ".join(failures)) from exc

            return _decode_optional
        variant_decs = tuple(compile_decoder(candidate, bindings) for candidate in args)
        disc_info = _discriminated_union_map(args, bindings)
        if disc_info is not None:
            disc_field, tag_types, tag_map = disc_info

            def _decode_disc_union(
                value,
                _disc=disc_field,
                _tag_types=tag_types,
                _tag_map=tag_map,
                _variants=variant_decs,
            ):
                if type(value) is dict:
                    tag = value.get(_disc)
                    tag_type = type(tag)
                    if tag_type in _tag_types:
                        target = _tag_map.get((tag_type, tag))
                        if target is not None:
                            try:
                                return target(value)
                            except (ProtocolError, ValueError, TypeError):
                                pass
                failures = []
                for dec in _variants:
                    try:
                        return dec(value)
                    except (ProtocolError, ValueError, TypeError) as exc:
                        failures.append(str(exc))
                raise ProtocolError("no declared union variant matches: " + "; ".join(failures))

            return _decode_disc_union

        def _decode_union(value, _variants=variant_decs):
            failures = []
            for dec in _variants:
                try:
                    return dec(value)
                except (ProtocolError, ValueError, TypeError) as exc:
                    failures.append(str(exc))
            raise ProtocolError("no declared union variant matches: " + "; ".join(failures))

        return _decode_union
    if origin is Literal:
        allowed_pairs = frozenset((type(item), item) for item in args)
        allowed_types = frozenset(type(item) for item in args)

        def _decode_literal(value, _pairs=allowed_pairs, _types=allowed_types):
            kind = type(value)
            if kind in _types and (kind, value) in _pairs:
                return value
            raise ProtocolError("invalid literal: " + repr(value))

        return _decode_literal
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
        return _decode_date
    if model_type is datetime:
        return _decode_datetime
    if origin is list:
        if len(args) != 1:
            msg = "unsupported list annotation: " + str(model_type)

            def _bad_list(value, _msg=msg):
                if type(value) is not list:
                    raise ProtocolError("expected JSON array")
                raise ProtocolError(_msg)

            return _bad_list
        item_dec = compile_decoder(args[0], bindings)

        def _decode_list(value, _dec=item_dec):
            if type(value) is not list:
                raise ProtocolError("expected JSON array")
            return [_dec(item) for item in value]

        return _decode_list
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            item_dec = compile_decoder(args[0], bindings)

            def _decode_var_tuple(value, _dec=item_dec, _map=map, _tuple=tuple):
                if type(value) is not list:
                    raise ProtocolError("expected JSON array")
                return _tuple(_map(_dec, value))

            return _decode_var_tuple
        item_decs = tuple(compile_decoder(t, bindings) for t in args)
        expected_len = len(item_decs)

        def _decode_fixed_tuple(value, _decs=item_decs, _len=expected_len, _zip=zip):
            if type(value) is not list:
                raise ProtocolError("expected JSON array")
            if len(value) != _len:
                raise ProtocolError("fixed tuple length mismatch")
            return tuple(dec(item) for dec, item in _zip(_decs, value))

        return _decode_fixed_tuple
    if origin in (dict, collections.abc.Mapping):
        key_dec = compile_decoder(args[0], bindings)
        val_dec = compile_decoder(args[1], bindings)

        def _decode_mapping(value, _kdec=key_dec, _vdec=val_dec):
            if type(value) is not dict:
                raise ProtocolError("expected JSON object")
            return MappingProxyType({_kdec(k): _vdec(v) for k, v in value.items()})

        return _decode_mapping
    concrete = origin or model_type
    if is_dataclass(concrete):
        nested_key = _resolve_bindings(concrete, args, bindings)
        field_list = fields(concrete)
        hints = get_type_hints(concrete)
        declared_names = frozenset(f.name for f in field_list)
        cls_name = concrete.__name__
        all_init = all(f.init for f in field_list)
        has_any_default = any(
            f.name not in ("status", "kind")
            and (f.default is not MISSING or f.default_factory is not MISSING)
            for f in field_list
        )
        if all_init and not has_any_default:
            field_pairs = tuple((f.name, compile_decoder(hints[f.name], nested_key)) for f in field_list)
            n_fields = len(field_pairs)

            def _decode_dc_required(
                value, _cls=concrete, _name=cls_name, _declared=declared_names, _pairs=field_pairs, _n=n_fields
            ):
                if type(value) is not dict:
                    raise ProtocolError("expected " + _name + " object")
                if not _declared.issuperset(value):
                    raise ProtocolError("unknown fields for " + _name)
                if len(value) != _n:
                    for fname, _ in _pairs:
                        if fname not in value:
                            raise ProtocolError("missing " + _name + "." + fname)
                return _construct_dataclass(_cls, _name, [dec(value[fname]) for fname, dec in _pairs])

            return _decode_dc_required
        field_specs = tuple(
            (
                f.name,
                compile_decoder(hints[f.name], nested_key),
                f.name not in ("status", "kind")
                and (f.default is not MISSING or f.default_factory is not MISSING),
                f.default,
                f.default_factory,
            )
            for f in field_list
        )

        def _decode_dc_defaults(
            value, _cls=concrete, _name=cls_name, _declared=declared_names, _specs=field_specs, _all_init=all_init
        ):
            if type(value) is not dict:
                raise ProtocolError("expected " + _name + " object")
            if not _declared.issuperset(value):
                raise ProtocolError("unknown fields for " + _name)
            if _all_init:
                args_out = []
                for fname, dec, has_default, default_val, default_factory in _specs:
                    if fname not in value:
                        if has_default:
                            args_out.append(default_factory() if default_factory is not MISSING else default_val)
                            continue
                        raise ProtocolError("missing " + _name + "." + fname)
                    args_out.append(dec(value[fname]))
                return _construct_dataclass(_cls, _name, args_out)
            kwargs = {}
            for fname, dec, has_default, default_val, default_factory in _specs:
                if fname not in value:
                    if has_default:
                        kwargs[fname] = default_factory() if default_factory is not MISSING else default_val
                        continue
                    raise ProtocolError("missing " + _name + "." + fname)
                kwargs[fname] = dec(value[fname])
            try:
                return _cls(**kwargs)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise ProtocolError(_name + ": " + str(exc)) from exc

        return _decode_dc_defaults
    msg = "unsupported declared type: " + str(model_type)

    def _unsupported(value, _msg=msg):
        raise ProtocolError(_msg)

    return _unsupported


def decode(model_type, value, _bindings=None):
    """Decode a declared type; reject extra fields, bool numbers and coercions."""
    key = frozenset(_bindings.items()) if _bindings else _EMPTY_BINDINGS
    try:
        decoder = compile_decoder(model_type, key)
    except TypeError:
        raise ProtocolError("unsupported declared type: " + str(model_type))
    return decoder(value)
