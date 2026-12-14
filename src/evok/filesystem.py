"""Filesystem operations shared by build and environment management."""

import os
from collections.abc import Callable, Iterator
from pathlib import Path


def walk_paths(
    root: Path, *, on_error: Callable[[OSError], None] | None = None
) -> Iterator[tuple[Path, list[str], list[str]]]:
    """Walk a tree without following directory symlinks, which are listed as files."""
    for directory, children, files in os.walk(root, onerror=on_error):
        path = Path(directory)
        links = {name for name in children if (path / name).is_symlink()}
        if links:
            children[:] = [name for name in children if name not in links]
            files.extend(sorted(links))
        yield path, children, files
