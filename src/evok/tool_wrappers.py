"""Build stable, argument-preserving managed tool launchers."""

import io
import os
import shlex
import sys
import sysconfig
import zipfile
from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path


def wrapper_bytes(root: Path, distribution: str, command: str) -> bytes:
    interpreter = str(Path(sys._base_executable).absolute())
    source = Path(__file__).absolute().parents[1]
    backend = find_spec("evok_build")
    if backend is None or backend.origin is None:
        raise ValueError("Unable to locate the installed Evok Build backend")
    paths = [str(source), str(Path(backend.origin).absolute().parents[1])]
    script = (
        f"import sys\nsys.path[:0] = {paths!r}\n"
        "from evok.managed_tools import launch\n"
        f"raise SystemExit(launch({str(root)!r}, {distribution!r}, {command!r}, sys.argv[1:]))\n"
    )
    if os.name != "nt":
        return f'#!/bin/sh\nexec {shlex.quote(interpreter)} -I -c {shlex.quote(script)} "$@"\n'.encode()

    architecture = sysconfig.get_platform().removeprefix("win-")
    if architecture not in {"amd64", "arm64"}:
        raise ValueError(f"No managed tool launcher for Windows Python on {architecture}")
    stub = files("evok").joinpath("_launchers", f"{architecture}-managed.exe").read_bytes()
    data = io.BytesIO(stub)
    data.seek(0, io.SEEK_END)
    interpreter_bytes = (interpreter + "\0").encode("utf-16-le")
    if len(interpreter_bytes) > 65531:
        raise ValueError("The interpreter path is too long for a Windows launcher")
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(zipfile.ZipInfo("__main__.py"), script)
        archive.comment = interpreter_bytes + len(interpreter_bytes).to_bytes(4, "little")
    return data.getvalue()
