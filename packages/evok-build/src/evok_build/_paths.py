"""Case-sensitive filesystem matching on every supported Python version."""

import fnmatch
import stat
from collections.abc import Iterator
from pathlib import Path


def glob_paths(root: Path, parts: tuple[str, ...]) -> Iterator[Path]:
    """Match path components without following links during recursive expansion."""

    def children(directory: Path) -> list[Path]:
        try:
            return list(directory.iterdir())
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return []

    def match(path: Path, remaining: tuple[str, ...]) -> Iterator[Path]:
        if not remaining:
            yield path
            return
        pattern, rest = remaining[0], remaining[1:]
        if pattern == "**":
            yield from match(path, rest)
            for child in children(path):
                try:
                    info = child.lstat()
                except FileNotFoundError:
                    continue
                reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                if stat.S_ISDIR(info.st_mode) and not reparse:
                    yield from match(child, remaining)
        else:
            for child in children(path):
                if fnmatch.fnmatchcase(child.name, pattern):
                    yield from match(child, rest)

    yield from dict.fromkeys(match(root, parts))
