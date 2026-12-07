"""Property-based regressions for client/server config, DownloadTaskManager, launch_id, and verify-install (Q8-Q9)."""
import importlib.util
import json
import os
from pathlib import Path
import random
import threading
import time
from types import SimpleNamespace

import pytest

from qmt_rpyc import config as client_config
from qmt_rpyc.adapters.bigqmt.bridge_queue import BRIDGE_VERSION
from qmt_rpyc.adapters.bigqmt.transport import _validate_timeout
from qmt_rpyc.cli import processes
from qmt_rpyc.contracts.common import CodesRequest
from qmt_rpyc.contracts.operations import CONTRACT_HASH, CONTRACT_VERSION
from qmt_rpyc.server import config as server_config
from qmt_rpyc.server.downloads import DownloadTaskManager
from qmt_rpyc.server.managed import Runtime as ManagedRuntime

REPO_ROOT = Path(__file__).resolve().parents[1]


# ===========================================================================
# Cluster Q8 (ed7294d, 1306265): Env creds, config bounds, DownloadTaskManager
# ===========================================================================


def test_q8_client_credential_resolution_precedence_without_keyring(tmp_path, monkeypatch):
    """Commit ed7294d: 100 random trials of overrides > env > profile > defaults without keyring."""
    rng = random.Random(80801)
    env_keys = (
        "QMT_RPYC_HOST",
        "QMT_RPYC_PORT",
        "QMT_RPYC_AUTH_KEY",
        "QMT_RPYC_TIMEOUT",
        "QMT_RPYC_TLS_CA",
        "QMT_RPYC_TLS_CERT",
        "QMT_RPYC_TLS_KEY",
    )

    for trial in range(100):
        cfg_path = tmp_path / f"client_{trial}.toml"
        monkeypatch.setenv("QMT_RPYC_CLIENT_CONFIG", str(cfg_path))
        for k in env_keys:
            monkeypatch.delenv(k, raising=False)

        mode = rng.choice(["plaintext", "env_only", "legacy_keyring"])
        prof_host = f"10.1.{trial % 250}.1"
        prof_port = rng.randint(1024, 65000)
        prof_timeout = float(rng.randint(5, 60))
        prof_secret = f"prof-secret-{trial}"

        if mode == "plaintext":
            client_config.save_profile(
                "office",
                {"host": prof_host, "port": prof_port, "timeout": prof_timeout},
                secret=prof_secret,
                store_plaintext=True,
                path=cfg_path,
            )
            expected_secret = prof_secret
        elif mode == "env_only":
            client_config.save_profile(
                "office",
                {"host": prof_host, "port": prof_port, "timeout": prof_timeout},
                secret=prof_secret,
                store_plaintext=False,
                path=cfg_path,
            )
            stored = client_config.load_profiles(cfg_path)["office"]
            assert "auth_key" not in stored
            assert stored["secret_store"] == "env"
            expected_secret = None
        else:
            cfg_path.write_text(
                f'[profiles.office]\nhost = "{prof_host}"\nport = {prof_port}\n'
                f'timeout = {prof_timeout}\nsecret_store = "keyring"\n',
                encoding="utf-8",
            )
            expected_secret = None

        env_secret = rng.choice([None, "", f"env-secret-{trial}"])
        if env_secret is not None:
            monkeypatch.setenv("QMT_RPYC_AUTH_KEY", env_secret)
            if env_secret != "":
                expected_secret = env_secret

        env_port = rng.choice([None, "", str(rng.randint(1024, 65000))])
        expected_port = prof_port
        if env_port is not None:
            monkeypatch.setenv("QMT_RPYC_PORT", env_port)
            if env_port != "":
                expected_port = int(env_port)

        override_secret = rng.choice([None, f"ovr-secret-{trial}"])
        override_port = rng.choice([None, rng.randint(1024, 65000)])
        overrides = {}
        if override_secret is not None:
            overrides["auth_key"] = override_secret
            expected_secret = override_secret
        if override_port is not None:
            overrides["port"] = override_port
            expected_port = override_port

        resolved = client_config.resolve_profile("office", overrides=overrides, path=cfg_path)
        assert resolved["host"] == prof_host
        assert resolved["port"] == expected_port
        assert resolved.get("auth_key") == expected_secret
        assert resolved["timeout"] == prof_timeout


def test_q8_server_secret_port_and_timeout_validation_boundaries(tmp_path, monkeypatch):
    """Commits ed7294d, 1306265: reject empty/placeholder secrets, invalid ports, non-positive timeouts."""
    rng = random.Random(80802)

    # 1) Auth keys: empty, whitespace-only, placeholder, non-str ALWAYS rejected; non-empty accepted.
    bad_secrets = ["", " ", "\t\n  ", "your-secret-key-here", None, 0, 123, True, False]
    while len(bad_secrets) < 100:
        bad_secrets.append("".join(rng.choice(" \t\r\n") for _ in range(rng.randint(0, 12))))

    for secret in bad_secrets:
        assert server_config.valid_auth_key(secret) is False
        cfg = {
            "adapter": "bigqmt",
            "bigqmt_pipe": "qmt_rpyc_bridge_v1",
            "auth_key": secret,
            "allow_insecure": False,
            "cache_policies": "{}",
            "cache_path": str(tmp_path / "c.sqlite3"),
        }
        with pytest.raises(ValueError, match="QMT_RPYC_AUTH_KEY"):
            server_config.validate_config(cfg)

    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_+"
    for _ in range(100):
        good = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 48)))
        if good == "your-secret-key-here":
            continue
        assert server_config.valid_auth_key(good) is True

    # 2) Ports: outside [1..65535] or non-int ALWAYS rejected; inside [1..65535] ALWAYS accepted.
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("", encoding="utf-8")
    for k in ("QMT_RPYC_PORT", "QMT_RPYC_BIGQMT_TIMEOUT", "QMT_HEARTBEAT_TIMEOUT"):
        monkeypatch.delenv(k, raising=False)

    invalid_ports = ["0", "-1", "-65535", "65536", "70000", "abc", "18.5", ""]
    while len(invalid_ports) < 100:
        p = rng.choice([rng.randint(-100000, 0), rng.randint(65536, 500000)])
        invalid_ports.append(str(p))

    for bad_port in invalid_ports:
        monkeypatch.setenv("QMT_RPYC_PORT", bad_port)
        with pytest.raises(ValueError, match="QMT_RPYC_PORT"):
            server_config.load_config(empty_env)

    for _ in range(100):
        valid_port = rng.randint(1, 65535)
        monkeypatch.setenv("QMT_RPYC_PORT", str(valid_port))
        loaded = server_config.load_config(empty_env)
        assert loaded["port"] == valid_port
    monkeypatch.delenv("QMT_RPYC_PORT", raising=False)

    # 3) Timeouts: non-positive, non-finite, bool, or out-of-range ALWAYS rejected.
    invalid_timeouts = [0, 0.0, -0.001, -1, -100.0, float("nan"), float("inf"), float("-inf"), True, False, "10", None]
    while len(invalid_timeouts) < 100:
        invalid_timeouts.append(rng.choice([-rng.uniform(0.0001, 1000.0), rng.uniform(120.001, 10000.0)]))

    for bad_t in invalid_timeouts:
        with pytest.raises(ValueError, match="bridge timeout"):
            _validate_timeout(bad_t, upper=120)

    for bad_hb in ("0", "-1", "-50", "notanint"):
        monkeypatch.setenv("QMT_HEARTBEAT_TIMEOUT", bad_hb)
        with pytest.raises(ValueError, match="QMT_HEARTBEAT_TIMEOUT"):
            server_config.load_config(empty_env)
    monkeypatch.delenv("QMT_HEARTBEAT_TIMEOUT", raising=False)


def test_q8_download_task_manager_bounded_history_malformed_progress_and_shutdown():
    """Commits 1306265, f653d66: 40 random submit/malformed-progress/shutdown sequences stay bounded."""
    rng = random.Random(80803)

    class _ExplodingMapping:
        def get(self, *_):
            raise RuntimeError("exploding progress payload")

    malformed_payloads = [None, 0, 42, 3.14, "halfway", ["a", "b"], (1, 2), object(), _ExplodingMapping()]

    for trial in range(40):
        max_completed = rng.randint(1, 12)
        max_workers = rng.randint(1, 3)
        mgr = DownloadTaskManager(max_workers=max_workers, max_completed=max_completed)
        submitted_ids = []
        n_tasks = rng.randint(max_completed + 1, max_completed + 18)

        for idx in range(n_tasks):
            mode = rng.choice(["ok_progress", "malformed_progress", "ok_simple", "fail_simple"])
            if mode == "ok_progress":
                def work_ok(callback=None, _i=idx):
                    callback({"total": 10, "finished": 10, "stockcode": "600000.SH", "message": "done"})
                    return {"ok": _i}
                tid = mgr.submit(work_ok, f"dl_{idx}", has_progress=True)
            elif mode == "malformed_progress":
                payload = rng.choice(malformed_payloads)

                def work_bad_prog(callback=None, _p=payload, _i=idx):
                    callback(_p)
                    return {"recovered": _i}

                tid = mgr.submit(work_bad_prog, f"dl_badprog_{idx}", has_progress=True)
            elif mode == "ok_simple":
                tid = mgr.submit(lambda _i=idx: {"v": _i}, f"simple_{idx}", has_progress=False)
            else:
                def work_fail():
                    raise RuntimeError("download error")
                tid = mgr.submit(work_fail, f"fail_{idx}", has_progress=False)
            submitted_ids.append(tid)

        # Wait briefly for all in-flight workers to settle.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            stats = mgr.get_stats()
            if stats["pending"] == 0 and stats["running"] == 0:
                break
            time.sleep(0.005)
        stats = mgr.get_stats()
        assert stats["pending"] == 0 and stats["running"] == 0
        assert stats["total"] <= max_completed

        # Shutdown and issue post-shutdown submits: never raise, always mark failed, stay bounded.
        mgr.shutdown()
        for post_idx in range(rng.randint(1, 6)):
            post_id = mgr.submit(lambda: {"late": post_idx}, f"post_{post_idx}", has_progress=rng.choice([True, False]))
            info = mgr.get_task(post_id)
            assert info is not None
            assert info["status"] == "failed"
            assert mgr.get_stats()["total"] <= max_completed


# ===========================================================================
# Cluster Q9 (1420ec5, 4f9cf22): launch_id readiness & verify-install.py
# ===========================================================================


def test_q9_launch_id_readiness_correlation_across_pid_mismatch(tmp_path, monkeypatch):
    """Commit 1420ec5: launch_id readiness succeeds despite PID mismatch & rejects mismatched launch_id."""
    rng = random.Random(90901)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    cfg = tmp_path / "config.env"
    cfg.write_text("", encoding="utf-8")

    # 1) 60 randomized trials of processes.launch() readiness correlation.
    for trial in range(60):
        launcher_pid = rng.randint(1000, 30000)
        server_pid = launcher_pid + rng.randint(1, 5000)  # Windows venv redirector PID mismatch
        captured = {}

        class _FakeChild:
            pid = launcher_pid

            def poll(self):
                return None

        def fake_popen(cmd, **kwargs):
            captured["env"] = dict(kwargs["env"])
            return _FakeChild()

        succeed = trial % 3 != 0
        wrong_polls = rng.randint(1, 5)
        poll_count = [0]
        fake_now = [100.0]

        def fake_status():
            idx = poll_count[0]
            poll_count[0] += 1
            real_id = captured["env"]["QMT_RPYC_LAUNCH_ID"]
            if succeed and idx >= wrong_polls:
                return {"status": "running", "pid": server_pid, "rpc_ready": True, "launch_id": real_id}
            # Mismatched launch_id (even with rpc_ready=True and pid==launcher_pid) or not ready yet.
            if rng.random() < 0.5:
                return {"status": "running", "pid": launcher_pid, "rpc_ready": True, "launch_id": f"stale-{idx}"}
            return {"status": "running", "pid": server_pid, "rpc_ready": False, "launch_id": real_id}

        monkeypatch.setattr(processes, "running", lambda: False)
        monkeypatch.setattr(processes.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(processes, "status", fake_status)
        monkeypatch.setattr(processes.time, "monotonic", lambda: fake_now[0])
        monkeypatch.setattr(processes.time, "sleep", lambda dt: fake_now.__setitem__(0, fake_now[0] + dt))

        if succeed:
            res = processes.launch(cfg, timeout=5.0)
            assert res["rpc_ready"] is True
            assert res["pid"] == server_pid != launcher_pid
            assert res["launch_id"] == captured["env"]["QMT_RPYC_LAUNCH_ID"]
            assert poll_count[0] == wrong_polls + 1
        else:
            with pytest.raises(RuntimeError, match="not ready"):
                processes.launch(cfg, timeout=0.5)

    # 2) ManagedRuntime pops QMT_RPYC_LAUNCH_ID from os.environ and echoes it in status.
    for _ in range(30):
        lid = f"{rng.getrandbits(128):032x}"
        monkeypatch.setenv("QMT_RPYC_LAUNCH_ID", lid)
        rt = ManagedRuntime()
        assert "QMT_RPYC_LAUNCH_ID" not in os.environ
        assert rt.handle("status", 5)["launch_id"] == lid
        assert rt.handle("status", 5)["rpc_ready"] is False
        rt.attach(SimpleNamespace(active=True), None, None)
        st = rt.handle("status", 5)
        assert st["launch_id"] == lid
        assert st["rpc_ready"] is True


def test_q9_verify_install_version_and_protocol_equivalence(monkeypatch):
    """Commit 4f9cf22: verify() succeeds iff contract == minor and bridge == minor (0.x) & version matches."""
    rng = random.Random(90902)
    spec = importlib.util.spec_from_file_location("q9_verify_install", REPO_ROOT / "verify-install.py")
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)

    # Real current installation must pass unmodified.
    baseline = verifier.verify(verifier.version.__version__)
    assert baseline["contract"] == baseline["bridge"] == CONTRACT_VERSION == BRIDGE_VERSION

    for _ in range(150):
        major = rng.choice(["0", "0", "0", "1"])
        minor = rng.randint(0, 30)
        patch = rng.randint(0, 15)
        suffix = rng.choice(["", "rc1", ".post1"])
        installed = f"{major}.{minor}.{patch}{suffix}"

        contract_ver = minor if rng.random() < 0.6 else rng.randint(0, 30)
        bridge_ver = minor if rng.random() < 0.6 else rng.randint(0, 30)
        exp_choice = rng.choice(["none", "match", "mismatch"])
        expected_version = None if exp_choice == "none" else (installed if exp_choice == "match" else installed + "+other")

        monkeypatch.setattr(verifier.version, "__version__", installed)
        monkeypatch.setattr(verifier, "CONTRACT_VERSION", contract_ver)
        monkeypatch.setattr(verifier, "BRIDGE_VERSION", bridge_ver)

        should_succeed = (
            (expected_version is None or expected_version == installed)
            and (major != "0" or (contract_ver == minor and bridge_ver == minor))
        )

        if should_succeed:
            result = verifier.verify(expected_version)
            assert result["version"] == installed
            assert result["contract"] == contract_ver
            assert result["bridge"] == bridge_ver
            assert result["contract_hash"] == CONTRACT_HASH
        else:
            with pytest.raises(ValueError) as exc_info:
                verifier.verify(expected_version)
            if expected_version is not None and expected_version != installed:
                assert "Expected qmt-rpyc" in str(exc_info.value)
            else:
                assert "Mixed installation" in str(exc_info.value)
