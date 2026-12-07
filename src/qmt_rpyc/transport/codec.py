"""Strict primitive JSON codec shared by client and server."""
from qmt_rpyc.contracts.errors import ProtocolError

from .codec_decoder import compile_decoder, decode
from .codec_primitives import dumps, encode, loads
from .codec_validator import compile_validator, validate

__all__ = [
    "ProtocolError",
    "compile_decoder",
    "compile_validator",
    "decode",
    "dumps",
    "encode",
    "loads",
    "validate",
]
