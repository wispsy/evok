"""Filesystem operations shared by build and environment management."""

import os
import re
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

if os.name == "nt":
    from evok._windows import open_regular
else:
    def open_regular(path: Path) -> int:
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)


def is_redirect(path: Path) -> bool:
    """Recognize symlinks and Windows reparse points without following them."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


_WINDOWS_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])")


def validate_windows_component(name: str) -> None:
    if (
        not name or name.startswith(" ") or name.endswith((" ", "."))
        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name)
        or _WINDOWS_RESERVED.fullmatch(name.partition(".")[0].rstrip(" ").upper())
    ):
        raise ValueError(f"Invalid Windows path component: {name!r}")


def walk_paths(
    root: Path, *, on_error: Callable[[OSError], None] | None = None
) -> Iterator[tuple[Path, list[str], list[str]]]:
    """Walk a tree without following directory symlinks, which are listed as files."""
    for directory, children, files in os.walk(root, onerror=on_error):
        path = Path(directory)
        links = {name for name in children if is_redirect(path / name)}
        if links:
            children[:] = [name for name in children if name not in links]
            files.extend(sorted(links))
        yield path, children, files
