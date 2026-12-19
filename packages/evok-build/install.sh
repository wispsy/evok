#!/bin/sh
set -eu

package='evok-build'
version='0.2.1'
commands=''
python=${PYTHON:-python3}
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    printf '%s requires Python 3.11+; set PYTHON to a supported interpreter.\n' "$package" >&2
    exit 1
fi

venv=${XDG_DATA_HOME:-"$HOME/.local/share"}/wispsy/$package-$version
bin=${WISPSY_BIN_DIR:-"$HOME/.local/bin"}
for path in "$venv" "$bin"; do
    case "$path" in
        /*) ;;
        *) printf 'Installation paths must be absolute.\n' >&2; exit 1 ;;
    esac
done

for entry in $commands; do
    link=$bin/$entry
    if [ -L "$link" ] && [ "$(readlink "$link")" = "$venv/bin/$entry" ]; then
        continue
    fi
    if [ -e "$link" ] || [ -L "$link" ]; then
        printf 'Cannot install over %s. Set WISPSY_BIN_DIR to an unused directory.\n' "$link" >&2
        exit 1
    fi
done

if [ -e "$venv" ] || [ -L "$venv" ]; then
    if [ ! -f "$venv/.wispsy-install" ] ||
       [ "$(cat "$venv/.wispsy-install")" != "$package==$version" ]; then
        printf 'Cannot install over %s.\n' "$venv" >&2
        exit 1
    fi
else
    umask 077
    mkdir -p "${venv%/*}"
    mkdir "$venv"
    # The environment stays at its original path so console scripts keep valid shebangs.
    trap 'rm -rf -- "$venv"' EXIT
    trap 'exit 1' HUP INT TERM
    "$python" -m venv "$venv"
    "$venv/bin/python" -m pip --isolated --disable-pip-version-check --no-cache-dir install \
        --index-url https://pypi.org/simple/ --only-binary=:all: "$package==$version"
    printf '%s==%s\n' "$package" "$version" > "$venv/.wispsy-install"
    trap - EXIT HUP INT TERM
fi

"$venv/bin/python" -I -c 'from importlib.metadata import version; import evok_build; import sys; assert version(sys.argv[1]) == sys.argv[2]' "$package" "$version"
if [ -n "$commands" ]; then
    mkdir -p "$bin"
    for entry in $commands; do
        if [ ! -L "$bin/$entry" ]; then
            ln -s "$venv/bin/$entry" "$bin/$entry"
        elif [ "$(readlink "$bin/$entry")" != "$venv/bin/$entry" ]; then
            printf 'Cannot install over %s.\n' "$bin/$entry" >&2
            exit 1
        fi
    done
    printf 'Installed %s %s in %s\n' "$package" "$version" "$bin"
    case ":$PATH:" in
        *":$bin:"*) ;;
        *) printf 'Add %s to PATH to run %s.\n' "$bin" "$package" ;;
    esac
else
    printf 'Import evok_build with %s/bin/python\n' "$venv"
fi
