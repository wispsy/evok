"""Discover a compatible system or managed CPython for an Evok operation."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

from evok.pep440 import BitPackedVersion, SpecifierSet

_VERSION = re.compile(r"3\.\d+(?:\.\d+(?:(?:a|b|rc)\d+)?)?")
_EXECUTABLE = re.compile(r"python(?:3(?:\.\d+t?)?)?(?:\.exe)?", re.IGNORECASE)
_PROBE = """
import os, platform, struct, sys
identity = [
    os.path.normcase(os.path.realpath(sys.executable)),
    sys.implementation.name,
    platform.python_version(),
    sys.platform,
    platform.machine().lower(),
    struct.calcsize("P") * 8,
]
"""


@dataclass(frozen=True)
class Interpreter:
    executable: Path
    identity: list[str | int]

    @property
    def version(self) -> str:
        return self.identity[2]


def _inspect(executable: Path, *, timeout: float = 5) -> Interpreter:
    result = subprocess.run(
        [str(executable), "-I", "-S", "-c", _PROBE + "\nimport json; print(json.dumps(identity))"],
        capture_output=True, text=True, check=True, timeout=timeout,
    )
    identity = json.loads(result.stdout)
    if not isinstance(identity, list) or len(identity) != 6:
        raise ValueError(f"Invalid interpreter identity from {executable}")
    identity_path, implementation, version, system, machine, bits = identity
    if identity_path != os.path.normcase(os.path.realpath(executable)):
        raise ValueError(f"Python executable location did not match {executable}")
    if implementation != "cpython" or not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError(f"Expected CPython at {executable}")
    if system != sys.platform or not isinstance(machine, str) or not machine or bits not in (32, 64):
        raise ValueError(f"Invalid Python platform or architecture at {executable}")
    return Interpreter(executable, identity)


def _path_candidates():
    seen = set()
    for entry in os.get_exec_path():
        directory = Path(entry)
        if not directory.is_absolute() or not directory.is_dir():
            continue
        # Windows Store aliases can launch an installer instead of Python.
        if os.name == "nt" and directory.name.lower() == "windowsapps":
            continue
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for executable in entries:
            if _EXECUTABLE.fullmatch(executable.name) and executable.is_file():
                resolved = os.path.normcase(os.path.realpath(executable))
                if resolved not in seen:
                    seen.add(resolved)
                    yield executable


def select_interpreter(
    request: str | None, root: Path | None, requires_python: str | None,
) -> Interpreter | None:
    """Apply explicit selection, the project pin, then host, PATH, or managed Python."""
    import platform
    import struct

    pin = root / ".python-version" if root is not None else None
    if request is None and pin is not None and pin.is_file():
        request = pin.read_text(encoding="utf-8").strip()
        if not _VERSION.fullmatch(request):
            raise ValueError(f"{pin} must contain one CPython version such as 3.14")
    specifier = SpecifierSet(requires_python or "")
    supported = SpecifierSet(">=3.11")
    architecture = [platform.machine().lower(), struct.calcsize("P") * 8]

    def matches(version: str) -> bool:
        return supported.contains(version, prereleases=True) and specifier.contains(
            version, prereleases=True,
        )

    if request is not None and not _VERSION.fullmatch(request):
        executable = Path(request).expanduser().absolute()
        if not executable.is_file():
            raise ValueError(f"Python executable does not exist: {executable}")
        candidate = _inspect(executable)
        if not matches(candidate.version):
            raise ValueError(f"Python {candidate.version} does not satisfy {requires_python or '>=3.11'}")
        if candidate.identity[4:] != architecture:
            raise ValueError(f"Python at {executable} uses a different architecture from Evok")
        return candidate

    current = platform.python_version()
    if sys.implementation.name == "cpython" and matches(current) and (
        request is None or current == request or current.rsplit(".", 1)[0] == request
    ):
        return None
    candidates = []
    for path in _path_candidates():
        try:
            candidate = _inspect(path)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        version = candidate.version
        if matches(version) and candidate.identity[4:] == architecture and (
            request is None or version == request or version.rsplit(".", 1)[0] == request
        ):
            candidates.append(candidate)
    if not candidates:
        from evok.managed_python import ManagedPythons

        for installed in ManagedPythons().installed():
            version = installed.release.version
            if matches(version) and (request in (None, version, version.rsplit(".", 1)[0])):
                candidate = _inspect(installed.executable)
                if candidate.version == version and candidate.identity[4:] == architecture:
                    return candidate
        choice = f" matching {request}" if request else ""
        requirement = f" satisfying {requires_python}" if requires_python else ""
        raise ValueError(
            f"No installed CPython{choice}{requirement} on PATH or in the managed store for this architecture"
        )
    return max(candidates, key=lambda candidate: BitPackedVersion(candidate.version))


def run_with_interpreter(interpreter: Interpreter, args: list[str]) -> int:
    """Start the same CLI under the selected runtime and verify it again there."""
    evok = Path(__file__).absolute().parents[1]
    backend = find_spec("evok_build")
    if backend is None or backend.origin is None:
        raise ValueError("Unable to locate the installed Evok Build backend")
    backend_root = Path(backend.origin).absolute().parents[1]
    bootstrap = _PROBE + """
import json
if identity != json.loads(sys.argv[1]):
    raise SystemExit("Python identity changed after interpreter selection")
sys.path[:0] = json.loads(sys.argv[2])
from evok.cli import main
raise SystemExit(main(sys.argv[3:], _selected=True))
"""
    result = subprocess.run(
        [
            str(interpreter.executable), "-I", "-c", bootstrap,
            json.dumps(interpreter.identity), json.dumps([str(evok), str(backend_root)]), *args,
        ],
        check=False,
    )
    return result.returncode if result.returncode >= 0 else 128 - result.returncode
