"""Verify the files recorded by a completed Evok installation."""

import base64
import csv
import hashlib
import io
import os
import stat
from importlib.util import source_from_cache
from pathlib import Path, PurePosixPath

from evok.filesystem import is_redirect, open_regular, walk_paths
from evok.venv_paths import python_path, scripts_path

RECEIPT_NAME = ".evok-environment.json"
PREVIOUS_NAME = ".evok-previous"
_ACTIVATION_SCRIPTS = {
    "activate", "activate.csh", "activate.fish", "Activate.ps1", "activate.bat", "deactivate.bat",
}


def _inside(root: Path, path: Path) -> Path:
    normalized = Path(os.path.normpath(path))
    if not normalized.is_relative_to(root) or normalized.resolve(strict=True) != normalized:
        raise ValueError(f"Installed path escapes the environment or uses a symlink: {path}")
    if is_redirect(normalized) or not stat.S_ISREG(normalized.stat().st_mode):
        raise ValueError(f"Installed path is not a regular file: {path}")
    return normalized


def _generated_bytecode(path: Path) -> bool:
    if path.suffix != ".pyc" or is_redirect(path) or not path.is_file():
        return False
    try:
        return Path(source_from_cache(path)).is_file()
    except ValueError:
        return False


def _layout(root: Path) -> dict:
    def reraise(error: OSError) -> None:
        raise error

    entries = {}
    scripts = scripts_path(root)
    for directory, directories, files in walk_paths(root, on_error=reraise):
        for name in directories:
            path = directory / name
            if name != "__pycache__":
                entries[path.relative_to(root).as_posix()] = path.lstat().st_mode
        for name in files:
            path = directory / name
            if directory.name == "__pycache__" and _generated_bytecode(path):
                continue
            mode = path.lstat().st_mode
            if directory == root and name in (RECEIPT_NAME, PREVIOUS_NAME) and stat.S_ISREG(mode):
                continue
            value = [mode]
            if is_redirect(path):
                if os.name == "nt":
                    raise ValueError(f"Unexpected reparse point in the environment: {path}")
                value.append(os.readlink(path))
            elif directory == scripts and stat.S_ISREG(mode) and (
                name in _ACTIVATION_SCRIPTS or (os.name == "nt" and name in {"python.exe", "pythonw.exe"})
            ):
                with os.fdopen(open_regular(path), "rb") as stream:
                    value.append(hashlib.file_digest(stream, "sha256").hexdigest())
            entries[path.relative_to(root).as_posix()] = value
    return dict(sorted(entries.items()))


def _interpreter_identity(root: Path) -> str:
    python = python_path(root)
    if os.name == "nt":
        with os.fdopen(open_regular(_inside(root, python)), "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    if python.parent.resolve(strict=True) != python.parent or not python.is_symlink():
        raise ValueError(f"Expected the virtual environment interpreter symlink at {python}")
    return str(python.resolve(strict=True))


def snapshot(environment: Path, records: list[PurePosixPath]) -> dict:
    """Capture the installed RECORD hashes, interpreter, and environment layout."""
    return {
        "python": _interpreter_identity(environment),
        "config": hashlib.sha256((environment / "pyvenv.cfg").read_bytes()).hexdigest(),
        "records": {
            record.as_posix(): hashlib.sha256((environment / record).read_bytes()).hexdigest()
            for record in records
        },
        "layout": _layout(environment),
    }


def verify(environment: Path, manifest: object, *, require_layout: bool = False) -> bool:
    """Verify recorded package contents and the environment layout when available."""
    if not isinstance(manifest, dict):
        return False
    if set(manifest) - {"layout"} != {"python", "config", "records"}:
        return False
    if require_layout and "layout" not in manifest:
        return False
    try:
        config = _inside(environment, environment / "pyvenv.cfg")
        if (
            _interpreter_identity(environment) != manifest["python"]
            or not os.access(python_path(environment), os.X_OK)
            or hashlib.sha256(config.read_bytes()).hexdigest() != manifest["config"]
        ):
            return False
        records = manifest["records"]
        if not isinstance(records, dict):
            return False
        for name, digest in records.items():
            record = _inside(environment, environment / name)
            raw = record.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                return False
            for name, recorded_hash, size in csv.reader(io.StringIO(raw.decode("utf-8"))):
                installed = _inside(environment, record.parent.parent / name)
                if installed == record and not recorded_hash and not size:
                    continue
                if installed.stat().st_size != int(size):
                    return False
                with installed.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").digest()
                encoded = base64.urlsafe_b64encode(digest).decode().rstrip("=")
                if recorded_hash != "sha256=" + encoded:
                    return False
        if "layout" in manifest and manifest["layout"] != _layout(environment):
            return False
    except (OSError, RuntimeError, ValueError, csv.Error):
        return False
    return True
