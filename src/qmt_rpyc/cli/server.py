"""qmt-rpyc Windows server command-line interface."""

from contextlib import ExitStack
import getpass
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from qmt_rpyc import QmtClient, processes
from qmt_rpyc.adapters.bigqmt.winpipe import DEFAULT_PIPE, pipe_path
from qmt_rpyc.adapters.registry import ADAPTERS, DEFAULT_ADAPTER, select_adapter
from qmt_rpyc.cli.common import (
    ArgumentParser,
    add_version_argument,
    emit_interrupted,
)
from qmt_rpyc.installation import Installation, is_manager, manifest_path
from qmt_rpyc.server.config import (
    DEFAULT_PORT,
    batch_workers,
    default_server_dir as server_dir,
    effective_values,
    read_env as _read_env,
    valid_auth_key,
    write_env as _write_env,
)
from qmt_rpyc.server.environment import private_ipv4_addresses
from qmt_rpyc.server.redaction import mask_account

FIREWALL_RULE = "qmt-rpyc server"


def config_path(value=None):
    return Path(value).expanduser() if value else server_dir() / "config.env"


def _emit(value, compact=False, stream=None):
    stream = stream or sys.stdout
    print(
        json.dumps(
            value,
            ensure_ascii=getattr(stream, 'encoding', None) not in ('utf-8', 'UTF-8'),
            default=str,
            **({"separators": (",", ":")} if compact else {"indent": 2})
        ),
        file=stream,
    )


def _confirm(prompt, default=False, assume_yes=False):
    if assume_yes:
        return True
    suffix = " [Y/n]: " if default else " [y/N]: "
    answer = input(prompt + suffix).strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


def _masked_summary(values):
    account = values.get("QMT_ACCOUNT_ID", "")
    return {
        "host": values.get("QMT_RPYC_HOST"),
        "port": values.get("QMT_RPYC_PORT"),
        "adapter": values.get("QMT_RPYC_ADAPTER", DEFAULT_ADAPTER),
        "bigqmt_pipe": values.get("QMT_RPYC_BIGQMT_PIPE", DEFAULT_PIPE),
        "account": mask_account(account) if account else "(managed by QMT strategy)",
        "auth_key": "set" if values.get("QMT_RPYC_AUTH_KEY") else "missing",
    }


def _next_command(args, command):
    parts = ["qmt-rpyc-server"]
    if args.config:
        parts.extend(["--config", str(config_path(args.config))])
    parts.append(command)
    return subprocess.list2cmdline(parts)


def _cmd_init(args):
    target = config_path(args.config)
    source = Path(args.import_env).expanduser() if args.import_env else None
    if source is None:
        current = Path.cwd() / ".env"
        if current.exists():
            source = current
    imported = _read_env(source) if source and source.exists() else {}
    if imported:
        if args.non_interactive and not args.yes:
            raise ValueError("Importing an existing .env non-interactively requires --yes")
        _emit({"import_candidate": str(source),
               "summary": _masked_summary(imported)}, args.compact)
        if not _confirm(
                "Import this configuration?", default=True,
                assume_yes=args.yes):
            imported = {}

    current = _read_env(target)
    values = dict(current)
    values.update(imported)
    if args.adapter:
        adapter = select_adapter(args.adapter)
    else:
        try:
            adapter = select_adapter(os.environ.get(
                "QMT_RPYC_ADAPTER", values.get("QMT_RPYC_ADAPTER", DEFAULT_ADAPTER),
            ))
        except ValueError:
            adapter = select_adapter(DEFAULT_ADAPTER)
    values["QMT_RPYC_ADAPTER"] = adapter.name
    addresses = private_ipv4_addresses()

    default_host = (
        values.get("QMT_RPYC_HOST")
        or (addresses[0] if addresses else "127.0.0.1")
    )
    if args.non_interactive:
        host = args.host or default_host
        port = args.port or int(values.get("QMT_RPYC_PORT", DEFAULT_PORT))
    else:
        if addresses:
            print("Detected private addresses: {}".format(
                ", ".join(addresses)
            ))
        host = args.host or input(
            "Listen address [{}]: ".format(default_host)
        ).strip() or default_host
        port = args.port or int(input(
            "Listen port [{}]: ".format(
                values.get("QMT_RPYC_PORT", DEFAULT_PORT)
            )
        ).strip() or values.get("QMT_RPYC_PORT", DEFAULT_PORT))

    existing_key = values.get("QMT_RPYC_AUTH_KEY")
    auth_key = os.environ.get("QMT_RPYC_AUTH_KEY") or existing_key
    generated = False
    if not valid_auth_key(auth_key):
        candidate = secrets.token_urlsafe(32)
        if args.non_interactive:
            auth_key = candidate
            generated = True
        else:
            choice = input(
                "Press Enter to generate a strong key, or type 'c' "
                "to enter a custom key: "
            ).strip().lower()
            if choice == "c":
                auth_key = getpass.getpass("Custom authentication key: ")
                if not valid_auth_key(auth_key):
                    raise ValueError(
                        "custom authentication key must not be empty or use "
                        "the placeholder"
                    )
            else:
                auth_key = candidate
                generated = True

    account = (
        args.account if args.account is not None
        else values.get("QMT_ACCOUNT_ID", "")
    )
    values.update({
        "QMT_RPYC_HOST": host,
        "QMT_RPYC_PORT": str(port),
        "QMT_RPYC_AUTH_KEY": auth_key,
        "QMT_ACCOUNT_ID": account,
    })
    _write_env(target, values)

    result = {
        "status": "ok",
        "config_path": str(target),
        "summary": _masked_summary(values),
        "next_steps": [
            _next_command(args, "check"),
            _next_command(args, "start"),
        ],
    }
    if generated:
        result["auth_key_once"] = auth_key
    _emit(result, args.compact)


def _validate_values(values):
    errors = []
    adapter = None
    try:
        adapter = select_adapter(values.get("QMT_RPYC_ADAPTER", DEFAULT_ADAPTER))
    except ValueError as exc:
        errors.append(str(exc))
    auth_key = values.get("QMT_RPYC_AUTH_KEY", "")
    if not valid_auth_key(auth_key):
        errors.append(
            "QMT_RPYC_AUTH_KEY is missing or still uses the placeholder"
        )
    if adapter is not None and adapter.name == "bigqmt":
        try:
            pipe_path(values.get("QMT_RPYC_BIGQMT_PIPE", DEFAULT_PIPE))
        except ValueError as exc:
            errors.append(str(exc))
    try:
        port = int(values.get("QMT_RPYC_PORT", DEFAULT_PORT))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        errors.append("QMT_RPYC_PORT must be between 1 and 65535")
    if "QMT_BATCH_MAX_WORKERS" in values:
        try:
            batch_workers({"batch_workers": values["QMT_BATCH_MAX_WORKERS"]})
        except ValueError as exc:
            errors.append(str(exc))
    if bool(values.get("QMT_RPYC_TLS_KEY")) != bool(
            values.get("QMT_RPYC_TLS_CERT")):
        errors.append("TLS key and certificate must be configured together")
    return errors


def _cmd_check(args):
    path = config_path(args.config)
    values = effective_values(path)
    checks = []

    def add(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add("config", path.exists(), str(path))
    errors = _validate_values(values)
    add("config_values", not errors, "; ".join(errors))
    version_ok = sys.version_info >= (3, 9)
    add("python", version_ok, sys.version.split()[0])
    try:
        adapter = select_adapter(values.get("QMT_RPYC_ADAPTER", DEFAULT_ADAPTER))
    except ValueError:
        adapter = None
    if adapter is None:
        adapter_ok = False
        add("adapter", False, "Invalid adapter selection")
    else:
        adapter_ok = True
        add("strategy_bridge_mode", True, "Checking the local BigQMT strategy pipe")

    connected = False
    if not errors and adapter_ok:
        try:
            ConnectionManager = adapter.connection_type()
            manager = ConnectionManager(
                account_id=values.get("QMT_ACCOUNT_ID", ""),
                pipe_name=values["QMT_RPYC_BIGQMT_PIPE"],
                request_timeout=int(values["QMT_RPYC_BIGQMT_TIMEOUT"]),
            )
            try:
                # probe() blocks for one real attempt; start() only schedules
                # a background connection and would always report success.
                connected = manager.probe()
            finally:
                manager.stop()
        except Exception as e:
            detail = "{}: {}".format(type(e).__name__, e)
        else:
            detail = "" if connected else "initial QMT connection failed"
    else:
        detail = "skipped because configuration failed"
    add("qmt_connection", connected, detail)

    port_ok = False
    if not errors:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind((
                values.get("QMT_RPYC_HOST", "127.0.0.1"),
                int(values.get("QMT_RPYC_PORT", DEFAULT_PORT)),
            ))
            port_ok = True
            detail = ""
        except OSError as e:
            detail = str(e)
        finally:
            listener.close()
    else:
        detail = "skipped because configuration failed"
    add("listen_port", port_ok, detail)

    ok = all(item["ok"] for item in checks)
    _emit({"status": "ok" if ok else "failed", "checks": checks},
          args.compact)
    return 0 if ok else 1


def _cmd_start(args):
    if args.foreground:
        from qmt_rpyc.server.managed import run
        return run(str(config_path(args.config).resolve()), args.verbose, foreground=True)
    with processes.command_lock(action=args.command):
        result = processes.launch(config_path(args.config), args.verbose)
    _emit(result, args.compact)
    return 0


def _cmd_stop(args):
    with processes.command_lock(action=args.command):
        result = processes.stop(args.timeout)
    _emit(result, args.compact)
    return 0


def _cmd_restart(args):
    with processes.command_lock(action=args.command):
        was_running = processes.running()
        state = processes.read_state() if was_running else {}
        path = args.config or state.get('config') or config_path()
        environment = dict(os.environ)
        if was_running:
            # Reproduce original non-secret overrides from the running instance;
            # preserve QMT_RPYC_AUTH_KEY if supplied in the current shell.
            auth_key = environment.get('QMT_RPYC_AUTH_KEY')
            for key in list(environment):
                if key.startswith(('QMT_', 'QMT_RPYC_')):
                    del environment[key]
            environment.update(state.get('overrides', {}))
            if auth_key is not None:
                environment['QMT_RPYC_AUTH_KEY'] = auth_key
            processes.stop(args.timeout)
        result = processes.launch(
            path,
            state.get('verbose', False) if was_running else False,
            environment=environment,
        )
    _emit(result, args.compact)
    return 0


def _client_from_server_config(path, overrides=None):
    values = effective_values(path, overrides=overrides)
    tls = None
    server_cert = values.get("QMT_RPYC_TLS_CERT")
    if server_cert:
        if values.get("QMT_RPYC_TLS_CA"):
            raise RuntimeError(
                "status cannot probe an mTLS server without a distinct client "
                "certificate; use qmt-rpyc-client check with a TLS profile"
            )
        tls = {"ca_certs": server_cert}
    host = values.get("QMT_RPYC_HOST", "127.0.0.1")
    if host == "0.0.0.0":
        host = "127.0.0.1"
    return QmtClient.connect(
        host,
        port=int(values.get("QMT_RPYC_PORT", DEFAULT_PORT)),
        auth_key=values.get("QMT_RPYC_AUTH_KEY"),
        timeout=3,
        tls_config=tls,
    )


def _cmd_status(args):
    result = processes.status()
    if result.get('rpc_ready'):
        state = processes.read_state()
        try:
            with _client_from_server_config(
                state.get('config') or config_path(args.config),
                overrides=state.get('overrides'),
            ) as client:
                from qmt_rpyc.transport.codec import encode
                result['health'] = encode(client.system.get_health())
        except Exception as exc:
            result['health_error'] = str(exc)
    _emit(result, args.compact)
    return 0


def _cmd_update(args):
    config = str(config_path(args.config).resolve()) if args.config else None
    if is_manager():
        from qmt_rpyc.cli.deployment import change
        result = change(args, config=config, rollback=args.command == 'rollback')
    elif args.command == 'rollback':
        raise RuntimeError('Rollback requires a managed installation. Run the launcher in the managed bin directory.')
    else:
        from qmt_rpyc.cli.update import execute
        result = execute(args, server=True, config=config)
    _emit(result, args.compact)
    return 0


def _cmd_uninstall(args):
    if not args.yes:
        if not _confirm(
                "Uninstall the managed qmt-rpyc environment?",
                default=False):
            return 1
    with ExitStack() as locks:
        if manifest_path().exists():
            if not is_manager():
                raise RuntimeError("Use the managed bin launcher to uninstall the service.")
            locks.enter_context(processes.command_lock(action="uninstall"))
            installed = Installation.read()
            for release in (installed.active, installed.previous):
                if release:
                    locks.enter_context(processes.command_lock(release.prefix, action="uninstall"))
                    if processes.running(release.prefix):
                        raise RuntimeError("Stop the running service before uninstalling.")
            root = server_dir()
            directories = [root / "manager", root / "releases"]
            files = [manifest_path(), root / "bin" / "qmt-rpyc-server.cmd",
                     root / "bin" / "qmt-rpyc-client.cmd"]
        else:
            directories = [server_dir() / "venv"]
            files = [server_dir() / "qmt-rpyc-server.bat"]
        _remove_installation(directories, files, args.purge)
    _emit({"status": "uninstall_scheduled", "purge": args.purge},
          args.compact)
    return 0


def _remove_installation(directories, files, purge):
    root = server_dir()
    if sys.platform == "win32":
        script = Path(os.environ.get("TEMP", str(root))) / (
            "qmt-rpyc-uninstall-{}.bat".format(os.getpid())
        )
        lines = [
            "@echo off",
            "chcp 65001 >nul",
            "ping 127.0.0.1 -n 3 >nul",
        ]
        lines.extend('del /q "{}" 2>nul'.format(path) for path in files)
        lines.extend('rmdir /s /q "{}"'.format(path) for path in directories)
        if purge:
            lines.append('rmdir /s /q "{}"'.format(root))
        lines.append('del /q "%~f0"')
        script.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
        subprocess.Popen(
            ["cmd.exe", "/c", str(script)],
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    else:
        for path in files:
            path.unlink(missing_ok=True)
        for path in directories:
            if path.exists():
                shutil.rmtree(path)
        if purge and root.exists():
            shutil.rmtree(root)


def _cmd_firewall(args):
    if sys.platform != "win32":
        raise RuntimeError("Windows firewall commands require Windows")
    values = effective_values(config_path(args.config))
    port = str(values.get("QMT_RPYC_PORT", DEFAULT_PORT))
    if args.firewall_command == "add":
        command = [
            "netsh", "advfirewall", "firewall", "add", "rule",
            "name={}".format(FIREWALL_RULE),
            "dir=in", "action=allow", "protocol=TCP",
            "localport={}".format(port), "profile=private",
        ]
    else:
        command = [
            "netsh", "advfirewall", "firewall", "delete", "rule",
            "name={}".format(FIREWALL_RULE),
        ]
    subprocess.run(command, check=True)
    _emit({"status": "ok", "command": args.firewall_command,
           "port": port}, args.compact)


def _cmd_qmt_generate(args):
    from qmt_rpyc.adapters.bigqmt.strategy import build
    values = effective_values(config_path(args.config))
    pipe_name = values["QMT_RPYC_BIGQMT_PIPE"]
    output = Path(args.output).expanduser()
    if output.exists() and not args.force:
        raise FileExistsError("{} already exists; pass --force".format(output))
    data = build(pipe_name).encode("gbk")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation also prevents overwriting a file created concurrently.
    with output.open("wb" if args.force else "xb") as stream:
        stream.write(data)
    _emit({"status": "ok", "output": str(output), "pipe_name": pipe_name}, args.compact)


def build_parser():
    parser = ArgumentParser(
        prog="qmt-rpyc-server",
        description=(
            "Configure, validate, and run the qmt-rpyc server beside a "
            "Windows full QMT (BigQMT) installation."
        ),
        epilog="""Getting started (Windows, Python 3.9+):
  qmt-rpyc-server init
  qmt-rpyc-server check
  qmt-rpyc-server start

'start' runs in the background by default; pass --foreground to run in the
current console. Global options must appear before COMMAND. Run
'qmt-rpyc-server COMMAND --help' for command-specific details.""",
    )
    add_version_argument(parser)
    parser.add_argument(
        "--config",
        help=(
            "server config.env path; must appear before COMMAND "
            "(default: see 'config-path')"
        ),
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="emit compact single-line JSON; must appear before COMMAND",
    )
    sub = parser.add_subparsers(
        dest="command",
        required=True,
        title="commands",
        metavar="COMMAND",
    )

    init = sub.add_parser(
        "init",
        help="create or update server config.env",
        description=(
            "Create or update config.env, optionally importing an existing "
            ".env file and generating or setting QMT_RPYC_AUTH_KEY."
        ),
        epilog="""Examples:
  qmt-rpyc-server init
  qmt-rpyc-server init --host 192.168.1.20
  qmt-rpyc-server --config D:\\qmt\\config.env init --import-env D:\\qmt\\.env
  qmt-rpyc-server init --non-interactive --yes""",
    )
    init.add_argument(
        "--import-env",
        help="import initial values from this .env file",
    )
    init.add_argument(
        "--adapter",
        choices=tuple(ADAPTERS),
        help="persist the QMT adapter selection",
    )
    init.add_argument("--host", help="server listen address (default: existing, detected private IPv4, or 127.0.0.1)")
    init.add_argument("--port", type=int, help="server listen port (default: existing or 18812)")
    init.add_argument(
        "--account",
        help="optional account ID metadata",
    )
    init.add_argument(
        "--yes",
        action="store_true",
        help="confirm importing an existing .env without prompting",
    )
    init.add_argument(
        "--non-interactive",
        action="store_true",
        help="do not prompt; importing an existing .env also requires --yes",
    )
    init.set_defaults(func=_cmd_init)

    check = sub.add_parser(
        "check",
        help="validate configuration, BigQMT pipe, and listen port",
        description=(
            "Validate config.env, Python, the local BigQMT strategy pipe, "
            "and availability of the listen address."
        ),
        epilog="""Run this before each manual start:
  qmt-rpyc-server check

If configuration is missing or invalid, run:
  qmt-rpyc-server init""",
    )
    check.set_defaults(func=_cmd_check)
    start = sub.add_parser(
        "start",
        help="start the server in the background",
        description=(
            "Start one background server for this Python environment. "
            "Use --foreground to debug in the current console."
        ),
        epilog="""Example:
  qmt-rpyc-server start

Use qmt-rpyc-server stop to drain requests and stop the background service.
For console debugging: qmt-rpyc-server start --foreground""",
    )
    start.add_argument(
        "--verbose",
        action="store_true",
        help="enable verbose server logging",
    )
    start.add_argument("--foreground", action="store_true", help="run in the current console")
    start.set_defaults(func=_cmd_start)
    stop = sub.add_parser(
        "stop",
        help="drain requests and stop the local server",
        description="Stop the local server after draining in-flight requests.",
    )
    stop.add_argument("--timeout", type=float, default=60, help="drain timeout in seconds (default: 60)")
    stop.set_defaults(func=_cmd_stop)

    restart = sub.add_parser(
        "restart",
        help="drain and restart the local server",
        description=(
            "Drain and restart the local server, reusing the running instance's "
            "config (unless --config is given) and non-secret overrides."
        ),
    )
    restart.add_argument("--timeout", type=float, default=60, help="drain timeout in seconds (default: 60)")
    restart.set_defaults(func=_cmd_restart)

    status = sub.add_parser(
        "status",
        help="show local server process state and live health",
        description=(
            "Report local process state even when RPC is unavailable, "
            "and include live health when available."
        ),
        epilog="""Example:
  qmt-rpyc-server status""",
    )
    status.set_defaults(func=_cmd_status)
    path = sub.add_parser(
        "config-path",
        help="print the effective server configuration path",
        description="Print the config.env path selected by global options.",
    )
    path.set_defaults(func=lambda args: _emit(
        {"config_path": str(config_path(args.config))}, args.compact
    ))

    update = sub.add_parser(
        "update", help="upgrade locally and leave the service stopped",
        description="Managed installs prepare and verify a new environment before draining and switching. "
                    "Ordinary installs update in place. Both wait for the final result.",
        epilog="Examples:\n  qmt-rpyc-server update\n  qmt-rpyc-server update --pre\n  qmt-rpyc-server update --version 0.10.0",
    )
    from qmt_rpyc.cli.update import add_arguments
    add_arguments(update)
    update.set_defaults(func=_cmd_update)

    rollback = sub.add_parser(
        "rollback", help="switch to the previous managed release",
        description="Check the previous installation offline, drain the local service, "
                    "and switch back without starting it or changing configuration.",
    )
    rollback.set_defaults(func=_cmd_update)

    uninstall = sub.add_parser(
        "uninstall",
        help="remove the managed server environment",
        description=(
            "Remove the managed virtual environment and launcher. "
            "Configuration and logs remain unless --purge is supplied."
        ),
        epilog="""Examples:
  qmt-rpyc-server uninstall
  qmt-rpyc-server uninstall --purge --yes""",
    )
    uninstall.add_argument(
        "--purge",
        action="store_true",
        help="also remove managed configuration and logs",
    )
    uninstall.add_argument(
        "--yes",
        action="store_true",
        help="uninstall without asking for confirmation",
    )
    uninstall.set_defaults(func=_cmd_uninstall)

    firewall = sub.add_parser(
        "firewall",
        help="manage the Windows private-network firewall rule",
        description=(
            "Add or remove the qmt-rpyc inbound TCP rule for Windows private "
            "networks. Administrator privileges are normally required."
        ),
        epilog="""Examples (run in an elevated terminal):
  qmt-rpyc-server firewall add
  qmt-rpyc-server firewall remove""",
    )
    firewall_sub = firewall.add_subparsers(
        dest="firewall_command",
        required=True,
        title="firewall commands",
        metavar="COMMAND",
    )
    firewall_sub.add_parser(
        "add",
        help="allow the configured TCP port on private networks",
        description=(
            "Add the qmt-rpyc inbound TCP rule for the configured port."
        ),
    )
    firewall_sub.add_parser(
        "remove",
        help="remove the qmt-rpyc firewall rule",
        description="Remove the qmt-rpyc Windows firewall rule.",
    )
    firewall.set_defaults(func=_cmd_firewall)

    qmt = sub.add_parser(
        "qmt", help="generate artifacts for full QMT",
        description="Generate the standalone BigQMT bridge strategy without running QMT or RPC.",
    )
    qmt_sub = qmt.add_subparsers(
        dest="qmt_command",
        required=True,
        title="qmt commands",
        metavar="COMMAND",
    )
    generate = qmt_sub.add_parser(
        "generate", help="write the BigQMT bridge strategy",
        description="Write a GBK-encoded Python 3.6 strategy using the configured local pipe name.",
        epilog="Example: qmt-rpyc-server qmt generate --output bigqmt_strategy.py",
    )
    generate.add_argument("--output", required=True, help="output strategy path; creates parent directories")
    generate.add_argument("--force", action="store_true", help="overwrite an existing output file")
    generate.set_defaults(func=_cmd_qmt_generate)
    return parser


def main(argv=None):
    from qmt_rpyc.cli.deployment import route
    argv = sys.argv[1:] if argv is None else argv
    args = None
    try:
        code = route(argv, server=True)
        if code is not None:
            return code
        args = build_parser().parse_args(argv)
        return args.func(args) or 0
    except KeyboardInterrupt:
        return emit_interrupted(
            _emit, getattr(args, "compact", False)
        )
    except ModuleNotFoundError as e:
        missing = (e.name or "").split(".", 1)[0]
        payload = {
            "status": "error",
            "error_type": type(e).__name__,
            "error_message": str(e),
        }
        if missing in ("dotenv",):
            payload["hint"] = (
                "Install server dependencies with: python -m pip install "
                "\"qmt-rpyc[server]\"."
            )
        _emit(payload, getattr(args, "compact", False), sys.stderr)
        return 1
    except Exception as e:
        _emit({
            "status": "error",
            "error_type": type(e).__name__,
            "error_message": str(e),
        }, getattr(args, "compact", False), sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
