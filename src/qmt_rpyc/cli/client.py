"""CLI for the fixed, typed operation contract."""
import argparse
import getpass
import json
import os
import sys

from qmt_rpyc import QmtClient
from qmt_rpyc.cli.common import ArgumentParser, add_version_argument, emit_interrupted
from qmt_rpyc.client.debug import DebugClient, DebugError
from qmt_rpyc.config import (
    DEFAULT_PROFILE,
    delete_profile,
    load_profiles,
    save_profile,
)
from qmt_rpyc.contracts.downloads import TaskRef
from qmt_rpyc.contracts.errors import ProtocolError, QmtAuthError, QmtError
from qmt_rpyc.contracts.operations import OPERATIONS
from qmt_rpyc.cli.api_help import describe_api, list_apis, render_description, render_list
from qmt_rpyc.transport.codec import decode, encode

EXIT_USAGE = 2
EXIT_CONFIRMATION = 3
EXIT_CONNECTION = 4
EXIT_REMOTE = 5


def _emit(value, compact=False, stream=None):
    stream = stream or sys.stdout
    print(json.dumps(encode(value), ensure_ascii=getattr(stream, 'encoding', None) not in ('utf-8', 'UTF-8'),
                     indent=None if compact else 2), file=stream)


def _connect(args):
    overrides = {
        "host": getattr(args, "host", None),
        "port": getattr(args, "port", None),
        "timeout": getattr(args, "timeout", None),
    }
    return QmtClient.connect_profile(args.profile, **overrides)


def _cmd_init(args):
    profile = args.profile
    existing = load_profiles().get(profile, {})
    default_host = existing.get("host", "127.0.0.1")
    default_port = existing.get("port", 18812)
    if args.non_interactive:
        host = args.host or default_host
        raw_port = args.port or default_port
    else:
        host = args.host or input(
            "Server host [{}]: ".format(default_host)
        ).strip() or default_host
        raw_port = args.port or input(
            "Server port [{}]: ".format(default_port)
        ).strip() or default_port
    store_plaintext = args.store_plaintext
    secret = None
    if store_plaintext:
        secret = os.environ.get("QMT_RPYC_AUTH_KEY")
        if not secret:
            if args.non_interactive:
                raise ValueError(
                    "QMT_RPYC_AUTH_KEY is required in non-interactive mode "
                    "with --store-plaintext"
                )
            secret = getpass.getpass("Authentication key: ")
        if not secret.strip() or secret == "your-secret-key-here":
            raise ValueError(
                "authentication key must not be empty or use the placeholder"
            )
    port = int(raw_port)
    if not 1 <= port <= 65535:
        raise ValueError("server port must be between 1 and 65535")
    timeout = float(args.timeout or existing.get("timeout", 30))
    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")

    values = {
        "host": host,
        "port": port,
        "timeout": timeout,
        "ca_certs": args.ca_certs or existing.get("ca_certs"),
        "certfile": args.certfile or existing.get("certfile"),
        "keyfile": args.keyfile or existing.get("keyfile"),
        "output": existing.get("output", "json"),
    }
    path = save_profile(
        profile, values, secret=secret, store_plaintext=store_plaintext
    )
    next_steps = [
        "qmt-rpyc-client check --profile {}".format(profile),
        "qmt-rpyc-client api list market",
    ]
    if not store_plaintext:
        next_steps.insert(0, "export QMT_RPYC_AUTH_KEY='<server-auth-key>'")
    _emit({
        "status": "ok",
        "profile": profile,
        "config_path": str(path),
        "secret_store": "config" if store_plaintext else "env",
        "next_steps": next_steps,
    }, args.compact)


def _cmd_profile(args):
    profiles = load_profiles()
    if args.profile_command == "list":
        _emit(sorted(profiles), args.compact)
        return
    if args.profile_command == "show":
        if args.name not in profiles:
            raise KeyError("profile {!r} does not exist".format(args.name))
        value = dict(profiles[args.name])
        if "auth_key" in value:
            value["auth_key"] = "***"
        _emit(value, args.compact)
        return
    if args.profile_command == "delete":
        if args.name not in profiles:
            raise KeyError("profile {!r} does not exist".format(args.name))
        if not args.yes:
            answer = input(
                "Delete profile {!r}? [y/N]: ".format(
                    args.name
                )
            ).strip().lower()
            if answer not in ("y", "yes"):
                raise RuntimeError("profile was not deleted")
        delete_profile(args.name)
        _emit({"status": "deleted", "profile": args.name}, args.compact)


def _add_connection_options(parser, *, suppress_connection=False):
    hidden = argparse.SUPPRESS if suppress_connection else None
    parser.add_argument(
        "--profile",
        default=DEFAULT_PROFILE,
        help=hidden or "saved profile to use (default: %(default)s)",
    )
    parser.add_argument(
        "--host",
        help=hidden or "override the profile's server host for this call",
    )
    parser.add_argument(
        "--port",
        type=int,
        help=hidden or "override the profile's server port for this call",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        help=hidden or "override the RPC timeout in seconds for this call",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="emit compact single-line JSON",
    )


def _cmd_check(args):
    with _connect(args) as client:
        health = client.system.get_health()
        _emit(dict(status='ok' if health.connected else 'degraded', profile=args.profile,
                   health=health, capabilities=client.capabilities()), args.compact)
        return 0 if health.connected else EXIT_CONNECTION


def _cmd_api(args):
    if args.api_command == 'list':
        result = list_apis(args.group)
        render = render_list
    else:
        result = describe_api(args.operation)
        render = render_description
    if args.json or args.compact:
        _emit(result, args.compact)
    else:
        print(render(result))


def _read_request(args):
    if args.request:
        if args.request == '-':
            value = json.load(sys.stdin)
        else:
            with open(args.request, encoding='utf-8') as stream:
                value = json.load(stream)
        if type(value) is not dict or set(value) != {'operation', 'payload'}:
            raise ValueError('request must contain operation and payload')
        return value['operation'], value['payload']
    return args.operation, json.loads(args.payload)


def _execute(args, operation, payload):
    if type(operation) is not str or operation not in OPERATIONS:
        raise ValueError('unknown operation')
    spec = OPERATIONS[operation]
    request = decode(spec.request_type, payload)
    if spec.mutation and operation.startswith('trading.') and not args.confirm_trading:
        _emit(dict(status='confirmation_required', operation=operation), args.compact, sys.stderr)
        return EXIT_CONFIRMATION
    with _connect(args) as client:
        _emit(client._invoke(operation, request), args.compact)
    return 0


def _cmd_call(args):
    return _execute(args, *_read_request(args))


def _cmd_download(args):
    if args.download_command == 'start':
        return _execute(args, 'downloads.start_' + args.kind, json.loads(args.payload))
    with _connect(args) as client:
        status = client.downloads.get_task(args.task_id)
        if args.download_command == 'wait':
            status = client.downloads.handle(TaskRef(status.task_id, status.kind)).wait(args.wait_timeout, args.interval)
        _emit(status, args.compact)
        return EXIT_REMOTE if status.status == 'failed' else 0


def _cmd_self_test(args):
    with _connect(args) as client:
        result = client.self_test()
        _emit(result, args.compact)
        return EXIT_REMOTE if result['failed'] else 0


def _cmd_debug(args):
    if (args.debug_command == 'call' and args.target.startswith('trader.')
            and not args.target.split('.', 1)[1].startswith('query_') and not args.confirm_trading):
        _emit(dict(status='confirmation_required', target=args.target), args.compact, sys.stderr)
        return EXIT_CONFIRMATION
    try:
        with DebugClient.connect_profile(args.profile, host=args.host, port=args.port, timeout=args.timeout) as client:
            if args.debug_command == 'describe':
                result = client.describe(args.target)
            else:
                result = client.call(args.target, json.loads(args.args), json.loads(args.kwargs))
            _emit(result, args.compact)
            return 0
    except DebugError as exc:
        _emit(dict(status='error', error=exc.error), args.compact, sys.stderr)
        return EXIT_REMOTE


def _cmd_update(args):
    from qmt_rpyc.installation import is_manager
    if is_manager():
        from qmt_rpyc.cli.deployment import change
        result = change(args)
    else:
        from qmt_rpyc.cli.update import execute
        result = execute(args)
    _emit(result, args.compact)
    return 0


def build_parser():
    parser = ArgumentParser(
        prog='qmt-rpyc-client',
        description='Configure client profiles, inspect the local API contract, and invoke qmt-rpyc operations.',
        epilog="""Quick start:
  qmt-rpyc-client init --host 192.168.1.20
  export QMT_RPYC_AUTH_KEY='<server-auth-key>'
  qmt-rpyc-client check
  qmt-rpyc-client api list
  qmt-rpyc-client call market.get_ticks --payload '{"codes":["510050.SH"]}'

Exit codes: 0 ok, 2 usage/input error, 3 trading confirmation required,
4 connection/auth error, 5 remote operation error.
Run 'qmt-rpyc-client COMMAND --help' for command-specific options.""",
    )
    add_version_argument(parser)
    sub = parser.add_subparsers(
        dest='command',
        required=True,
        title='commands',
        metavar='COMMAND',
    )

    from qmt_rpyc.cli.update import add_arguments
    update = sub.add_parser(
        'update',
        help='upgrade qmt-rpyc in this Python environment',
        description=(
            'Install and verify a qmt-rpyc release in the current Python environment. '
            'Rejects editable installs; drains and stops a running local server without restarting it.'
        ),
        epilog="""Examples:
  qmt-rpyc-client update
  qmt-rpyc-client update --pre
  qmt-rpyc-client update --version 0.10.0""",
    )
    add_arguments(update)
    update.add_argument('--compact', action='store_true', help='emit compact single-line JSON')
    update.set_defaults(func=_cmd_update)

    init = sub.add_parser(
        'init',
        help='create or update a connection profile',
        description=(
            'Save server connection settings to a named profile in client.toml. '
            'By default, QMT_RPYC_AUTH_KEY is read from the environment at runtime.'
        ),
        epilog="""Examples:
  qmt-rpyc-client init
  qmt-rpyc-client init --profile prod --host 192.168.1.20 --port 18812 --non-interactive""",
    )
    init.add_argument(
        '--profile',
        default=DEFAULT_PROFILE,
        help='profile name to create or update (default: %(default)s)',
    )
    init.add_argument('--host', help='server host to save (default: existing or 127.0.0.1)')
    init.add_argument('--port', type=int, help='server port to save (default: existing or 18812)')
    init.add_argument('--timeout', type=float, help='RPC timeout in seconds to save (default: existing or 30)')
    init.add_argument('--ca-certs', help='CA certificate path for verifying the server over TLS')
    init.add_argument('--certfile', help='client certificate path for mTLS')
    init.add_argument('--keyfile', help='client private key path for mTLS')
    init.add_argument(
        '--store-plaintext',
        action='store_true',
        help='save auth_key in client.toml (0600) instead of reading QMT_RPYC_AUTH_KEY at runtime',
    )
    init.add_argument(
        '--non-interactive',
        action='store_true',
        help='do not prompt for missing values',
    )
    init.add_argument('--compact', action='store_true', help='emit compact single-line JSON')
    init.set_defaults(func=_cmd_init)

    profile = sub.add_parser(
        'profile',
        help='list, inspect, or delete saved profiles',
        description='Manage saved connection profiles in client.toml. Place --compact before COMMAND.',
    )
    profile.add_argument('--compact', action='store_true', help='emit compact single-line JSON; must appear before COMMAND')
    profiles = profile.add_subparsers(
        dest='profile_command',
        required=True,
        title='profile commands',
        metavar='COMMAND',
    )
    profiles.add_parser(
        'list',
        help='list saved profile names',
        description='List all saved profile names in sorted order.',
    )
    show = profiles.add_parser(
        'show',
        help='show a saved profile (auth_key masked)',
        description='Print a saved profile with auth_key masked.',
    )
    show.add_argument('name', help='profile name to display')
    delete = profiles.add_parser(
        'delete',
        help='delete a saved profile',
        description='Delete a saved profile from client.toml.',
    )
    delete.add_argument('name', help='profile name to delete')
    delete.add_argument('--yes', action='store_true', help='delete without asking for confirmation')
    profile.set_defaults(func=_cmd_profile)

    check = sub.add_parser(
        'check',
        help='verify server connectivity, health, and capabilities',
        description='Connect to the server and print live health and adapter capabilities. Exits 4 if QMT is disconnected.',
    )
    _add_connection_options(check)
    check.set_defaults(func=_cmd_check)

    self_test = sub.add_parser(
        'self-test',
        help='run read-only probes against the server',
        description='Probe read-only typed operations on the server; unavailable capabilities are skipped. Exits 5 if any probe fails.',
    )
    _add_connection_options(self_test)
    self_test.set_defaults(func=_cmd_self_test)

    api = sub.add_parser(
        'api',
        help='inspect the local operation contract offline',
        description='List operations or inspect request, response, and error schemas locally without connecting to a server.',
        epilog="""Examples:
  qmt-rpyc-client api list
  qmt-rpyc-client api list market
  qmt-rpyc-client api describe market.get_daily_bars
  qmt-rpyc-client api describe market.get_daily_bars --json""",
    )
    _add_connection_options(api, suppress_connection=True)
    api.add_argument('--json', action='store_true', help='emit documented JSON instead of readable text')
    apis = api.add_subparsers(
        dest='api_command',
        required=True,
        title='api commands',
        metavar='COMMAND',
    )
    listing = apis.add_parser(
        'list',
        help='list available operations',
        description='List all public operations, or only those in a given group.',
    )
    listing.add_argument('group', nargs='?', help='optional group filter (e.g. market, options, trading)')
    describe = apis.add_parser(
        'describe',
        help='describe one operation schema and field meanings',
        description='Show request fields, defaults, return types, and error schema for one operation.',
    )
    describe.add_argument('operation', help='full operation name (e.g. market.get_ticks)')
    for child in (listing, describe):
        child.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='emit documented JSON')
        child.add_argument('--compact', action='store_true', default=argparse.SUPPRESS, help='emit compact single-line JSON')
    api.set_defaults(func=_cmd_api)

    call = sub.add_parser(
        'call',
        help='invoke a contract operation with a JSON payload',
        description=(
            'Validate a JSON payload locally against the operation schema and invoke it on the server. '
            'Use \'api describe OPERATION\' to inspect required fields.'
        ),
        epilog="""Examples:
  qmt-rpyc-client call market.get_ticks --payload '{"codes":["510050.SH"]}'
  qmt-rpyc-client call --request request.json
  echo '{"operation":"system.get_health","payload":{}}' | qmt-rpyc-client call --request -""",
    )
    _add_connection_options(call)
    call.add_argument('operation', nargs='?', help='full operation name (omit when using --request)')
    call.add_argument('--payload', default='{}', help='JSON object of request fields (default: {})')
    call.add_argument('--request', help='path to JSON file with {"operation", "payload"}; use - for stdin')
    call.add_argument(
        '--confirm-trading',
        action='store_true',
        help='confirm live trading mutations (trading.submit_order, trading.cancel_order); otherwise exits 3',
    )
    call.set_defaults(func=_cmd_call)

    download = sub.add_parser(
        'download',
        help='start, inspect, or wait for a server download task',
        description=(
            'Manage asynchronous server-side data downloads. '
            'Connection options (--profile, --host, --port, --timeout, --compact) must appear before COMMAND.'
        ),
        epilog="""Examples:
  qmt-rpyc-client download start history --payload '{"code":"510050.SH","period":"1d"}'
  qmt-rpyc-client download status TASK_ID
  qmt-rpyc-client download wait TASK_ID --wait-timeout 120""",
    )
    _add_connection_options(download)
    commands = download.add_subparsers(
        dest='download_command',
        required=True,
        title='download commands',
        metavar='COMMAND',
    )
    start = commands.add_parser(
        'start',
        help='start a download task and print its task reference',
        description='Start a history, financials, or index_weights download. Inspect payload fields with \'api describe downloads.start_<kind>\'.',
    )
    start.add_argument('kind', choices=('history', 'financials', 'index_weights'), help='download task kind')
    start.add_argument('--payload', default='{}', help='JSON payload for downloads.start_<kind> (default: {})')
    status = commands.add_parser(
        'status',
        help='check the current status of a download task',
        description='Fetch the current status and progress of a download task. Exits 5 if the task failed.',
    )
    status.add_argument('task_id', help='task ID returned by download start')
    wait = commands.add_parser(
        'wait',
        help='poll a download task until it finishes',
        description='Poll a download task until it completes or fails. Exits 5 if the task fails.',
    )
    wait.add_argument('task_id', help='task ID returned by download start')
    wait.add_argument('--wait-timeout', type=float, default=300, help='maximum seconds to wait (default: 300)')
    wait.add_argument('--interval', type=float, default=.5, help='polling interval in seconds (default: 0.5)')
    download.set_defaults(func=_cmd_download, confirm_trading=False)

    debug = sub.add_parser(
        'debug',
        help='run BigQMT diagnostics (requires server QMT_RPYC_DEBUG=1)',
        description=(
            'Inspect or invoke allowlisted read-only BigQMT strategy diagnostics and bridge helpers. '
            'Requires QMT_RPYC_DEBUG=1 on the server. Connection options (--profile, --host, --port, --timeout, --compact) must appear before COMMAND.'
        ),
        epilog="""Examples:
  qmt-rpyc-client debug describe
  qmt-rpyc-client debug describe bridge.health
  qmt-rpyc-client debug call bridge.health
  qmt-rpyc-client debug call context.get_full_tick --args '[["510050.SH"]]'""",
    )
    _add_connection_options(debug)
    debug_sub = debug.add_subparsers(
        dest='debug_command',
        required=True,
        title='debug commands',
        metavar='COMMAND',
    )
    describe = debug_sub.add_parser(
        'describe',
        help='list diagnostic targets or inspect one target signature',
        description='List available strategy/bridge targets and the read-only allowlist, or inspect one target.',
    )
    describe.add_argument('target', nargs='?', help='target name (context.NAME, global.NAME, or bridge.NAME); omit to list all')
    raw = debug_sub.add_parser(
        'call',
        help='invoke an allowlisted diagnostic target once',
        description='Call an allowlisted read-only BigQMT strategy diagnostic or bridge helper once without automatic retry.',
    )
    raw.add_argument('target', help='diagnostic target (context.NAME, global.NAME, or bridge.NAME)')
    raw.add_argument('--args', default='[]', help='JSON array of positional arguments (default: [])')
    raw.add_argument('--kwargs', default='{}', help='JSON object of keyword arguments (default: {})')
    raw.add_argument('--confirm-trading', action='store_true', help=argparse.SUPPRESS)
    debug.set_defaults(func=_cmd_debug)
    return parser


def main(argv=None):
    from qmt_rpyc.cli.deployment import route
    argv = sys.argv[1:] if argv is None else argv
    try:
        code = route(argv, server=False)
        if code is not None:
            return code
        args = build_parser().parse_args(argv)
        return args.func(args) or 0
    except KeyboardInterrupt:
        return emit_interrupted(_emit)
    except (QmtError, ProtocolError) as exc:
        value = dict(status='error', message=str(exc))
        if isinstance(exc, QmtError):
            value['error'] = exc.error
        _emit(value, stream=sys.stderr)
        return EXIT_REMOTE
    except (OSError, QmtAuthError) as exc:
        _emit(dict(status='error', message=str(exc)), stream=sys.stderr)
        return EXIT_CONNECTION
    except (ValueError, KeyError, RuntimeError) as exc:
        _emit(dict(status='error', message=str(exc)), stream=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
