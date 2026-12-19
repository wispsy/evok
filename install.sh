#!/bin/sh
set -eu

python=${PYTHON:-python3}
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    printf '%s\n' 'evok requires Python 3.11+; set PYTHON to a supported interpreter.' >&2
    exit 1
fi

venv=${XDG_DATA_HOME:-"$HOME/.local/share"}/wispsy/evok
bin=${WISPSY_BIN_DIR:-"$HOME/.local/bin"}
case "$venv" in
    /*) ;;
    *) printf '%s\n' 'XDG_DATA_HOME must be an absolute path.' >&2; exit 1 ;;
esac

for entry in ev evok; do
    link=$bin/$entry
    if [ -L "$link" ]; then
        if [ "$(readlink "$link")" = "$venv/bin/$entry" ]; then
            continue
        fi
    elif [ ! -e "$link" ]; then
        continue
    fi
    printf 'Cannot install over %s\n' "$link" >&2
    exit 1
done

"$python" -m venv "$venv"
"$venv/bin/python" -m pip install --upgrade --only-binary=:all: evok

mkdir -p "$bin"
for entry in ev evok; do
    if [ ! -L "$bin/$entry" ]; then
        ln -s "$venv/bin/$entry" "$bin/"
    fi
done
printf 'Installed evok in %s\n' "$bin"
case ":$PATH:" in
    *":$bin:"*) ;;
    *) printf 'Add %s to PATH to run ev.\n' "$bin" ;;
esac
