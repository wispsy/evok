"""Verify the files recorded by a completed Evok installation."""

import base64
import csv
import hashlib
import io
import os
import stat
from pathlib import Path, PurePosixPath


def _inside(root: Path, path: Path) -> Path:
    normalized = Path(os.path.normpath(path))
    if not normalized.is_relative_to(root) or normalized.resolve(strict=True) != normalized:
        raise ValueError(f"Installed path escapes the environment or uses a symlink: {path}")
    if not stat.S_ISREG(normalized.stat().st_mode):
        raise ValueError(f"Installed path is not a regular file: {path}")
    return normalized


def snapshot(environment: Path, records: list[PurePosixPath]) -> dict:
    """Capture hashes of the installed RECORDs and the virtual environment configuration."""
    return {
        "python": str((environment / "bin/python").resolve(strict=True)),
        "config": hashlib.sha256((environment / "pyvenv.cfg").read_bytes()).hexdigest(),
        "records": {
            record.as_posix(): hashlib.sha256((environment / record).read_bytes()).hexdigest()
            for record in records
        },
    }


def verify(environment: Path, manifest: object) -> bool:
    """Verify trusted RECORD hashes and every file they cover."""
    if not isinstance(manifest, dict) or set(manifest) != {"python", "config", "records"}:
        return False
    try:
        config = _inside(environment, environment / "pyvenv.cfg")
        python = environment / "bin/python"
        if (
            python.parent.resolve(strict=True) != python.parent
            or not python.is_symlink()
            or str(python.resolve(strict=True)) != manifest["python"]
            or not os.access(python, os.X_OK)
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
    except (OSError, RuntimeError, ValueError, csv.Error):
        return False
    return True
