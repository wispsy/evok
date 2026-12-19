#!/bin/sh
set -eu

python=${PYTHON:-python3}
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    printf '%s\n' 'evok-build requires Python 3.11+; set PYTHON to a supported interpreter.' >&2
    exit 1
fi

venv=${XDG_DATA_HOME:-"$HOME/.local/share"}/wispsy/evok-build
"$python" -m venv "$venv"
"$venv/bin/python" -m pip install --upgrade --only-binary=:all: evok-build

printf 'Import evok_build with %s\n' "$venv/bin/python"
