"""Project-local coordination and atomic configuration writes."""

from __future__ import annotations

import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from evok.filesystem import is_redirect

if os.name == "nt":
    from evok._windows import file_lock
else:
    import fcntl


@contextmanager
def directory_lock(path: Path, *, exclusive: bool, wait: bool, lock_file: Path):
    """Lock a directory or its companion lock file as supported by the host."""
    if os.name == "nt":
        if is_redirect(path) or not path.is_dir():
            raise ValueError(f"Expected an ordinary directory at {path}")
        with file_lock(lock_file, exclusive=exclusive, wait=wait):
            yield
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(descriptor, flags if wait else flags | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def project_mutex(root: Path):
    """Serialize Evok operations on a project or cache directory."""
    state = root / ".evok"
    if os.name == "nt":
        if is_redirect(state):
            raise ValueError(f"Expected an ordinary directory at {state}")
        state.mkdir(exist_ok=True)
    with directory_lock(root, exclusive=True, wait=True, lock_file=state / ".mutex"):
        if os.name == "nt":
            try:
                with (state / ".gitignore").open("xb") as ignore:
                    ignore.write(b"*\n")
            except FileExistsError:
                pass
        yield


def replace_project_file(path: Path, data: bytes) -> None:
    """Replace a project file atomically while retaining existing permissions."""
    if is_redirect(path):
        raise ValueError(f"Refusing to replace a symbolic link or reparse point at {path}")
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            if os.name != "nt":
                os.fchmod(stream.fileno(), mode)
            stream.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
