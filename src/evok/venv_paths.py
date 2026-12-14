"""Paths to the scripts and interpreters supplied by CPython virtual environments."""

import os
import sysconfig
from pathlib import Path


def scripts_path(environment: Path) -> Path:
    return Path(sysconfig.get_path("scripts", "venv", vars={"base": str(environment)}))


def python_path(environment: Path, *, gui: bool = False) -> Path:
    name = ("pythonw.exe" if gui else "python.exe") if os.name == "nt" else "python"
    return scripts_path(environment) / name
