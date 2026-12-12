#!/bin/sh
# Run in the current Bash or Zsh session so the command is immediately available.
# Keep pip settings, working directory and shell options local to this subshell.
qmt_rpyc_prepare_client() (
    root="$HOME/.local/share/qmt-rpyc-client"
    python="$root/venv/bin/python"
    if [ ! -x "$python" ]; then
        interpreter=python3
        if ! command -v python3 >/dev/null 2>&1; then
            interpreter=python
        fi
        if ! "$interpreter" -I -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
            echo 'The client requires Python 3.9+ with venv and pip.' >&2
            return 1
        fi
        "$interpreter" -I -m venv "$root/venv" || return 1
    fi
    if [ ! -f "$root/venv/pyvenv.cfg" ]; then
        echo "Expected a dedicated client environment in $root/venv" >&2
        return 1
    fi

    export PIP_CONFIG_FILE=/dev/null
    if "$python" -I -m qmt_rpyc.cli.client --version >/dev/null 2>&1; then
        "$python" -I -m qmt_rpyc.cli.client update || return 1
    else
        echo 'Installing the qmt-rpyc client from PyPI (network timeout: 120 s) ...'
        "$python" -I -m pip --isolated --require-virtualenv --disable-pip-version-check --no-input --timeout 120 \
            install --quiet --no-warn-script-location --only-binary=:all: \
            --index-url https://pypi.org/simple qmt-rpyc || return 1
    fi
    "$python" -I -m pip --isolated --disable-pip-version-check check || return 1
    "$python" -I -m qmt_rpyc.cli.client --version || return 1

    # Expose only the client, never the venv's python, pip or server launcher.
    mkdir -p "$root/bin" || return 1
    launcher=$(mktemp "$root/bin/client.XXXXXXXX") || return 1
    trap 'rm -f "$launcher"' EXIT
    printf '%s\n' '#!/bin/sh' 'exec "$HOME/.local/share/qmt-rpyc-client/venv/bin/python" -I -m qmt_rpyc.cli.client "$@"' > "$launcher" || return 1
    chmod 755 "$launcher" || return 1
    mv -f "$launcher" "$root/bin/qmt-rpyc-client" || return 1

    # Bash reads different files for login and interactive non-login shells.
    if [ -n "${ZSH_VERSION:-}" ]; then
        set -- "${ZDOTDIR:-$HOME}/.zshrc"
    elif [ -n "${BASH_VERSION:-}" ]; then
        login_file="$HOME/.profile"
        if [ -f "$HOME/.bash_profile" ]; then
            login_file="$HOME/.bash_profile"
        elif [ -f "$HOME/.bash_login" ]; then
            login_file="$HOME/.bash_login"
        fi
        set -- "$HOME/.bashrc" "$login_file"
    else
        set -- "$HOME/.profile"
    fi
    entry='case ":$PATH:" in *":$HOME/.local/share/qmt-rpyc-client/bin:"*) ;; *) export PATH="$HOME/.local/share/qmt-rpyc-client/bin:$PATH" ;; esac'
    for profile do
        if [ ! -f "$profile" ] || ! grep -Fqx "$entry" "$profile"; then
            printf '\n# qmt-rpyc-client\n%s\n' "$entry" >> "$profile" || return 1
        fi
    done

    # init writes the selected profile. Existing users only need a read-only check.
    "$python" -I -c '
import os
from qmt_rpyc.config import client_config_path
if client_config_path().is_file() or os.environ.get("QMT_RPYC_HOST"):
    print("Existing settings preserved. Run qmt-rpyc-client check or qmt-rpyc-client check --profile NAME.")
else:
    print("Ready. For a first connection, run qmt-rpyc-client init.")
'
)

if qmt_rpyc_prepare_client; then
    unset -f qmt_rpyc_prepare_client
    case ":$PATH:" in
        *":$HOME/.local/share/qmt-rpyc-client/bin:"*) ;;
        *) export PATH="$HOME/.local/share/qmt-rpyc-client/bin:$PATH" ;;
    esac
else
    unset -f qmt_rpyc_prepare_client
    false  # Pass on failure without explicitly exiting the calling shell.
fi
