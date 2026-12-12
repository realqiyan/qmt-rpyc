#!/bin/sh
# Run with Bash or Zsh. Use an isolated home even when invoked outside CI.
set -eu
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
export HOME="$scratch/client 测试"
export ZDOTDIR="$HOME"
export XDG_CONFIG_HOME="$HOME/.config"
export XDG_STATE_HOME="$HOME/.state"
export QMT_RPYC_CLIENT_CONFIG="$HOME/client.toml"
mkdir -p "$HOME/.local/bin"
printf '#!/bin/sh\nexit 42\n' > "$HOME/.local/bin/qmt-rpyc-client"
chmod 755 "$HOME/.local/bin/qmt-rpyc-client"
cp "$HOME/.local/bin/qmt-rpyc-client" "$scratch/original-cli"
export PATH="$HOME/.local/bin:$PATH"
printf '# preserve\n' > "$HOME/.bash_profile"
printf '# preserve\n' > "$HOME/.zshrc"
printf '[profiles.default]\nhost = "127.0.0.1"\nsecret_store = "config"\nauth_key = "%s"\n[profiles.office]\nhost = "localhost"\n' \
    "$(python3 -c 'import secrets;print(secrets.token_hex(16))')" > "$QMT_RPYC_CLIENT_CONFIG"
chmod 600 "$QMT_RPYC_CLIENT_CONFIG"
cp "$QMT_RPYC_CLIENT_CONFIG" "$scratch/original.toml"

original_python=$(command -v python3)
original_server=$(command -v qmt-rpyc-server || true)
original_path=$PATH
installer=$(cat ./install-client.sh)
venv="$HOME/.local/share/qmt-rpyc-client/venv"
mkdir -p "$venv/bin"
ln -s /usr/bin/false "$venv/bin/python"
if eval "$installer"; then
    echo 'Accepted a directory without pyvenv.cfg' >&2
    exit 1
fi
test "$original_path" = "$PATH"
test ! -f "$HOME/.bashrc"
test "$(cat "$HOME/.zshrc")" = '# preserve'
rm "$venv/bin/python"
eval "$installer" > "$scratch/setup.log"
grep -q 'qmt-rpyc-client check' "$scratch/setup.log"
if grep -q 'qmt-rpyc-client init' "$scratch/setup.log"; then exit 1; fi
bin="$HOME/.local/share/qmt-rpyc-client/bin"
test "$(command -v qmt-rpyc-client)" = "$bin/qmt-rpyc-client"
test "$(command -v python3)" = "$original_python"
test "$(command -v qmt-rpyc-server || true)" = "$original_server"
qmt-rpyc-client api describe market.get_ticks --json > "$scratch/operation.json"
grep -q 'market.get_ticks' "$scratch/operation.json"
qmt-rpyc-client profile list | grep -q 'office'
qmt-rpyc-client profile show default | grep -Fq '"***"'

first_path=$PATH
eval "$installer"
test "$first_path" = "$PATH"
cmp "$QMT_RPYC_CLIENT_CONFIG" "$scratch/original.toml"
cmp "$HOME/.local/bin/qmt-rpyc-client" "$scratch/original-cli"
if [ -n "${ZSH_VERSION:-}" ]; then
    set -- "$HOME/.zshrc"
else
    set -- "$HOME/.bash_profile" "$HOME/.bashrc"
    test ! -e "$HOME/.profile"
fi
for file do
    test "$(grep -c '^# qmt-rpyc-client$' "$file")" -eq 1
    PATH=$original_path
    source "$file"
    test "$PATH" = "$first_path"
done
grep -q '^# preserve$' "$HOME/.bash_profile"
grep -q '^# preserve$' "$HOME/.zshrc"
