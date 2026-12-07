"""Property-based regressions for contracts schema normalization, codec errors, and socket auth (Q1-Q2)."""
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import json
import random
import socket
import struct
import threading
from typing import Generic, List, Literal, Mapping, Optional, Tuple, TypeVar, Union, get_args, get_type_hints

import pytest

from qmt_rpyc.contracts.common import OperationError
from qmt_rpyc.contracts.errors import ProtocolError
from qmt_rpyc.contracts.operations import CONTRACT_HASH, CONTRACT_VERSION, OPERATIONS, manifest
from qmt_rpyc.contracts.schema import _type_name, schema
from qmt_rpyc.server import auth_limiter as auth_limiter_module
from qmt_rpyc.server.auth_limiter import AuthRateLimiter
from qmt_rpyc.server.draining import DrainingError, RequestGate
from qmt_rpyc.transport import auth as socket_auth
from qmt_rpyc.transport import codec
from qmt_rpyc.transport.messages import invoke


def _walk_json_strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _walk_json_strings(k)
            yield from _walk_json_strings(v)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk_json_strings(item)


def _canonical_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))



# ===========================================================================
# Cluster Q1 (6b0dcfb): Typing special-form normalization & canonical schemas
# ===========================================================================


_Q1_T = TypeVar("_Q1_T")
_Q1_U = TypeVar("_Q1_U")
_Q1_BOX_P = TypeVar("_Q1_BOX_P")
_Q1_PAIR_A = TypeVar("_Q1_PAIR_A")
_Q1_PAIR_B = TypeVar("_Q1_PAIR_B")


@dataclass(frozen=True)
class _Q1Box(Generic[_Q1_BOX_P]):
    value: _Q1_BOX_P
    note: Optional[str] = None


@dataclass(frozen=True)
class _Q1Pair(Generic[_Q1_PAIR_A, _Q1_PAIR_B]):
    left: _Q1_PAIR_A
    right: _Q1_PAIR_B
    tags: Tuple[str, ...] = ()


class _SyntheticTypingForm:
    """Mimics Python 3.9 typing._SpecialForm lacking __name__ and _name."""

    def __init__(self, qualified):
        self._qualified = qualified

    def __str__(self):
        return self._qualified


def test_q1_all_24_operations_schema_has_no_typing_prefix_and_is_canonical():
    """Commit 6b0dcfb: every registered operation & manifest emits no 'typing.' prefix."""
    assert len(OPERATIONS) == 24

    for op_name, op in sorted(OPERATIONS.items()):
        req_schema = schema(op.request_type)
        resp_schema = schema(op.response_type)
        for text in _walk_json_strings(req_schema):
            assert not text.startswith("typing."), (op_name, "request", text)
        for text in _walk_json_strings(resp_schema):
            assert not text.startswith("typing."), (op_name, "response", text)
        assert _canonical_json(req_schema) == _canonical_json(schema(op.request_type))
        assert _canonical_json(resp_schema) == _canonical_json(schema(op.response_type))

    err_schema = schema(OperationError)
    for text in _walk_json_strings(err_schema):
        assert not text.startswith("typing."), ("OperationError", text)

    doc_a = manifest()
    doc_b = manifest()
    canon_a = _canonical_json(doc_a)
    canon_b = _canonical_json(doc_b)
    assert canon_a == canon_b
    assert "typing." not in canon_a
    assert hashlib.sha256(canon_a.encode("utf-8")).hexdigest() == CONTRACT_HASH


def test_q1_random_nested_annotations_never_emit_typing_prefix_and_are_deterministic():
    """Commit 6b0dcfb: 120 random nested Union/Optional/Literal/Tuple/Generic/TypeVar trees."""
    rng = random.Random(10101)
    leaf_types = [int, str, float, bool, date, datetime, _Q1_T, _Q1_U]
    literal_pool = [
        Literal["a"],
        Literal["ok", "error"],
        Literal[1, 2, 3],
        Literal[True, False],
    ]

    def random_annotation(depth, allow_generic_dc=True):
        if depth <= 0:
            return rng.choice(leaf_types + literal_pool)
        choices = ["union", "optional", "literal", "var_tuple", "fixed_tuple", "list", "mapping"]
        if allow_generic_dc:
            choices.extend(["box", "pair"])
        kind = rng.choice(choices)
        if kind == "union":
            a = random_annotation(depth - 1, allow_generic_dc)
            b = random_annotation(depth - 1, allow_generic_dc)
            return Union[a, b]
        if kind == "optional":
            return Optional[random_annotation(depth - 1, allow_generic_dc)]
        if kind == "literal":
            return rng.choice(literal_pool)
        if kind == "var_tuple":
            return Tuple[random_annotation(depth - 1, allow_generic_dc), ...]
        if kind == "fixed_tuple":
            ar = rng.randint(1, 3)
            members = tuple(random_annotation(depth - 1, allow_generic_dc) for _ in range(ar))
            return Tuple[members]
        if kind == "list":
            return List[random_annotation(depth - 1, allow_generic_dc)]
        if kind == "mapping":
            return Mapping[str, random_annotation(depth - 1, allow_generic_dc)]
        if kind == "box":
            return _Q1Box[random_annotation(depth - 1, False)]
        return _Q1Pair[random_annotation(depth - 1, False), random_annotation(depth - 1, False)]

    # Explicit boundary checks for _type_name including Python 3.9 typing special forms.
    for special_name in ("Union", "Optional", "Literal", "Any", "Tuple", "Final", "ClassVar"):
        synthetic = _SyntheticTypingForm("typing." + special_name)
        assert _type_name(synthetic) == special_name
        assert not _type_name(synthetic).startswith("typing.")
    assert _type_name(Union) == "Union"
    assert _type_name(Literal) == "Literal"

    for trial in range(120):
        ann = random_annotation(rng.randint(0, 3))
        bindings = {}
        if rng.random() < 0.5:
            bindings[_Q1_T] = rng.choice([int, str, float, date])
        if rng.random() < 0.5:
            bindings[_Q1_U] = rng.choice([bool, str, datetime])

        s1 = schema(ann, bindings)
        s2 = schema(ann, bindings)
        c1 = _canonical_json(s1)
        c2 = _canonical_json(s2)
        assert c1 == c2, f"non-deterministic schema on trial {trial}"
        for text in _walk_json_strings(s1):
            assert not text.startswith("typing."), f"trial {trial} emitted typing prefix: {text}"


# ===========================================================================
# Cluster Q2 (f653d66, 1306265): OperationError codec, SERVER_DRAINING, auth
# ===========================================================================


def test_q2_operation_error_all_variants_round_trip_and_reject_tampering():
    """Commits f653d66, 1306265: all OperationError variants (incl. SERVER_DRAINING) round-trip."""
    hints = get_type_hints(OperationError)
    error_types = get_args(hints["error_type"])
    phases = get_args(hints["phase"])
    outcomes = get_args(hints["outcome"])
    assert "SERVER_DRAINING" in error_types

    rng = random.Random(20202)
    op_names = sorted(OPERATIONS)

    # Guarantee every variant of error_type, phase, outcome is tested, plus 150 random trials.
    combos = [
        (et, phases[i % len(phases)], outcomes[i % len(outcomes)])
        for i, et in enumerate(error_types)
    ]
    for _ in range(150):
        combos.append((rng.choice(error_types), rng.choice(phases), rng.choice(outcomes)))

    for idx, (et, phase, outcome) in enumerate(combos):
        err = OperationError(
            error_type=et,
            message=f"msg-{idx}-{rng.randint(0, 99999)}",
            operation=rng.choice(op_names),
            contract_version=rng.choice([CONTRACT_VERSION, 1, 9, 10]),
            phase=phase,
            outcome=outcome,
            request_id=f"{rng.getrandbits(128):032x}",
        )
        wire = codec.dumps(err)
        decoded = codec.decode(OperationError, codec.loads(wire))
        validated = codec.validate(OperationError, err)
        assert decoded == err
        assert validated == err

        # Tampering with error_type, phase, outcome, or bool contract_version must fail.
        raw = codec.loads(wire)
        tamper_kind = idx % 4
        if tamper_kind == 0:
            raw["error_type"] = "UNKNOWN_ERROR_TYPE"
        elif tamper_kind == 1:
            raw["phase"] = "unknown_phase"
        elif tamper_kind == 2:
            raw["outcome"] = "maybe"
        else:
            raw["contract_version"] = rng.choice([True, False])
        with pytest.raises(ProtocolError):
            codec.decode(OperationError, raw)

    # RequestGate draining semantics backing SERVER_DRAINING (f653d66).
    gate = RequestGate()
    with gate.admit():
        # Timeout during drain must roll back _draining so subsequent requests are admitted.
        with pytest.raises(TimeoutError):
            gate.drain(None, timeout=0.01)
    with gate.admit():
        pass
    gate.drain(None, timeout=0.05)
    with pytest.raises(DrainingError):
        with gate.admit():
            pass


def test_q2_socket_auth_challenge_response_property(monkeypatch):
    """Commits 1306265, f653d66: 200 random keys/nonces/versions/tamperings on socket HMAC auth.

    Note: 1306265's token-auth hardening evolved into challenge-response HMAC in
    ``qmt_rpyc.transport.auth`` plus ``AuthRateLimiter``.
    """
    from rpyc.utils.authenticators import AuthenticationError

    rng = random.Random(20203)

    def _random_key():
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_!@#$"
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 64)))

    # Boundary: empty, non-str, and bool keys are ALWAYS rejected.
    for bad_key in ("", None, 0, 123, True, False, b"bytes-key"):
        with pytest.raises(socket_auth.SocketAuthError):
            socket_auth._auth_digest(bad_key, 1, 1, b"\x00" * 32)

    # 200 randomized trials of valid & tampered challenge-response handshakes.
    for trial in range(200):
        key = _random_key()
        challenge = rng.randbytes(32) if hasattr(rng, "randbytes") else bytes(rng.getrandbits(8) for _ in range(32))
        digest = socket_auth._auth_digest(key, socket_auth.PROTOCOL_VERSION, socket_auth.PROTOCOL_VERSION, challenge)
        assert len(digest) == 32
        assert digest == socket_auth._auth_digest(key, socket_auth.PROTOCOL_VERSION, socket_auth.PROTOCOL_VERSION, challenge)

        # Sensitivity: changing key, server_version, client_version, or any bit of challenge changes digest.
        other_key = key + "x"
        assert digest != socket_auth._auth_digest(other_key, 1, 1, challenge)
        assert digest != socket_auth._auth_digest(key, 2, 1, challenge)
        assert digest != socket_auth._auth_digest(key, 1, 2, challenge)
        flip_pos = rng.randrange(32)
        mutated_challenge = bytearray(challenge)
        mutated_challenge[flip_pos] ^= 1 << rng.randrange(8)
        assert digest != socket_auth._auth_digest(key, 1, 1, bytes(mutated_challenge))

        # Full socketpair handshake: valid credentials always succeed and restore timeout.
        limiter = AuthRateLimiter()
        authenticator = socket_auth.make_server_authenticator(key, limiter, timeout=2.0)
        s_client, s_server = socket.socketpair()
        try:
            orig_client_timeout = rng.choice([None, 1.5, 5.0, 12.0])
            s_client.settimeout(orig_client_timeout)
            server_out = {}

            def run_server():
                try:
                    server_out["result"] = authenticator(s_server)
                except Exception as exc:
                    server_out["exc"] = exc

            t = threading.Thread(target=run_server)
            t.start()
            socket_auth.authenticate_client_socket(s_client, key, timeout=2.0)
            t.join(timeout=2.0)
            assert "exc" not in server_out, server_out.get("exc")
            _, meta = server_out["result"]
            assert meta["authenticated"] is True
            assert meta["protocol_version"] == socket_auth.PROTOCOL_VERSION
            assert s_client.gettimeout() == orig_client_timeout
        finally:
            s_client.close()
            s_server.close()

        # Negative / tampered trial (one tamper mode per trial across all modes).
        tamper = trial % 5
        limiter_bad = AuthRateLimiter()
        authenticator_bad = socket_auth.make_server_authenticator(key, limiter_bad, timeout=2.0)
        s_client, s_server = socket.socketpair()
        try:
            server_err = {}

            def run_server_bad():
                try:
                    authenticator_bad(s_server)
                except Exception as exc:
                    server_err["exc"] = exc

            t = threading.Thread(target=run_server_bad)
            t.start()
            if tamper == 0:
                # Wrong key.
                with pytest.raises(socket_auth.SocketAuthError):
                    socket_auth.authenticate_client_socket(s_client, other_key, timeout=2.0)
            elif tamper == 1:
                # Tampered digest bit.
                chal_frame = socket_auth._recv_exact(s_client, socket_auth._AUTH_CHALLENGE_SIZE)
                chal = chal_frame[-32:]
                bad_digest = bytearray(socket_auth._auth_digest(key, 1, 1, chal))
                bad_digest[rng.randrange(32)] ^= 0xFF
                s_client.sendall(socket_auth._AUTH_MAGIC + struct.pack("!H", 1) + bytes(bad_digest))
                assert socket_auth._recv_exact(s_client, 1) == socket_auth._AUTH_FAILED
            elif tamper == 2:
                # Wrong client protocol version.
                chal_frame = socket_auth._recv_exact(s_client, socket_auth._AUTH_CHALLENGE_SIZE)
                chal = chal_frame[-32:]
                wrong_ver = rng.randint(2, 65535)
                bad_digest = socket_auth._auth_digest(key, 1, wrong_ver, chal)
                s_client.sendall(socket_auth._AUTH_MAGIC + struct.pack("!H", wrong_ver) + bad_digest)
                assert socket_auth._recv_exact(s_client, 1) == socket_auth._AUTH_FAILED
            elif tamper == 3:
                # Wrong magic bytes.
                socket_auth._recv_exact(s_client, socket_auth._AUTH_CHALLENGE_SIZE)
                s_client.sendall(b"BADMAGIC" + struct.pack("!H", 1) + b"\x00" * 32)
                assert socket_auth._recv_exact(s_client, 1) == socket_auth._AUTH_FAILED
            else:
                # Truncated response (early close).
                socket_auth._recv_exact(s_client, socket_auth._AUTH_CHALLENGE_SIZE)
                cut = rng.randint(0, socket_auth._AUTH_RESPONSE_SIZE - 1)
                if cut:
                    s_client.sendall(b"Q" * cut)
                s_client.shutdown(socket.SHUT_WR)
            t.join(timeout=2.0)
            assert isinstance(server_err.get("exc"), AuthenticationError)
        finally:
            s_client.close()
            s_server.close()

    # Client rejects server protocol version mismatch.
    for bad_server_ver in (0, 2, 99, 65535):
        payload = socket_auth._AUTH_MAGIC + struct.pack("!H", bad_server_ver) + b"\x00" * 32

        class _ChunkedSock:
            def __init__(self, data):
                self._buf = data
                self._timeout = 7.5

            def recv(self, size):
                step = min(size, max(1, rng.randint(1, 7)))
                out, self._buf = self._buf[:step], self._buf[step:]
                return out

            def gettimeout(self):
                return self._timeout

            def settimeout(self, value):
                self._timeout = value

        sock = _ChunkedSock(payload)
        with pytest.raises(socket_auth.ProtocolVersionError):
            socket_auth.authenticate_client_socket(sock, "secret", timeout=1.0)
        assert sock.gettimeout() == 7.5


def test_q2_auth_rate_limiter_lockout_and_isolation_property(monkeypatch):
    """Commit 1306265: AuthRateLimiter enforces exact threshold, expiry, reset, and IP isolation."""
    rng = random.Random(20204)
    now = [1000.0]
    monkeypatch.setattr(auth_limiter_module.time, "time", lambda: now[0])

    for _ in range(100):
        limiter = AuthRateLimiter()
        ip_a = f"10.0.{rng.randint(0, 255)}.{rng.randint(1, 254)}"
        ip_b = f"192.168.{rng.randint(0, 255)}.{rng.randint(1, 254)}"
        max_fail = auth_limiter_module._MAX_FAILURES

        for count in range(1, max_fail):
            limiter.record_failure(ip_a)
            assert not limiter.is_locked(ip_a)
            assert not limiter.is_locked(ip_b)
            now[0] += rng.uniform(0.1, 2.0)

        limiter.record_failure(ip_a)
        assert limiter.is_locked(ip_a)
        assert not limiter.is_locked(ip_b)

        if rng.random() < 0.5:
            # Lockout expires strictly after _LOCKOUT_SECONDS.
            now[0] += auth_limiter_module._LOCKOUT_SECONDS - 1.0
            assert limiter.is_locked(ip_a)
            now[0] += 1.5
            assert not limiter.is_locked(ip_a)
        else:
            # record_success clears lockout and failure history immediately.
            limiter.record_success(ip_a)
            assert not limiter.is_locked(ip_a)


