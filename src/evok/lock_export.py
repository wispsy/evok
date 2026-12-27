"""Export exact remote wheel selections in standard interchange formats."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from evok.index import LocalWheelFile, SourceWheelFile
from evok.lockfile import _read_lock, environment_root
from evok.project import Project
from evok.resolver import canonical_name
from evok.targets import LockedTarget
from evok.wheel_tags import WheelName


def export_lock(project: Path | str, format: str, *, lock_target: str | None = None) -> str:
    """Read the current project lock and render a single wheel selection."""
    root = environment_root(project)
    lock = _read_lock(root, lock_target)
    if lock.editables:
        raise ValueError("Lock export does not support editable projects")
    entries = []
    for wheel in lock.wheels:
        filename = WheelName.parse(wheel.filename)
        if filename is None:
            raise ValueError("Invalid wheel in Evok lockfile")
        name = canonical_name(filename.distribution)
        if isinstance(wheel, (LocalWheelFile, SourceWheelFile)):
            raise TypeError(f"Lock export requires a remote wheel for {name}")
        url = urlsplit(wheel.url)
        if url.query or url.fragment or any(
            ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in wheel.url
        ):
            raise ValueError(f"Lock export requires a plain artifact URL for {name}")
        if format == "requirements" and unquote(url.path.rsplit("/", 1)[-1]) != wheel.filename:
            raise ValueError(f"Requirements export needs the wheel filename in the URL for {name}")
        entries.append((name, filename.version, wheel))
    entries.sort()
    lock._check_project(Project.load(root))
    if not isinstance(lock.target, LockedTarget):
        lock._check_host()

    if format == "requirements":
        return "".join(
            f"{name} @ {wheel.url} --hash=sha256:{wheel.sha256}\n"
            for name, _, wheel in entries
        )
    if format != "pylock":
        raise ValueError("Unknown lock export format")

    target = lock.target
    if not isinstance(target, LockedTarget):
        raise TypeError("pylock export requires a portable Evok lock target; run ev lock")
    if target.target.implementation != "cpython" or target.target.debug or target.target.free_threaded:
        raise ValueError("pylock export requires a standard CPython ABI")
    markers = target.target.markers()
    fields = ["implementation_name", "sys_platform", "platform_machine"]
    for field in ("platform_release", "platform_version"):
        if any(re.search(rf"\b{field}\b", marker) for marker, _, _ in target.markers):
            fields.append(field)
    if any(field not in markers or re.search(r"""['"\\\x00-\x1f]""", markers[field]) for field in fields):
        raise ValueError("The Evok target contains an unsupported environment marker value")
    environment = " and ".join(f"{field} == '{markers[field]}'" for field in fields)
    rows = [
        'lock-version = "1.0"',
        'created-by = "evok"',
        f'requires-python = "=={target.target.python_full_version}"',
        f"environments = [{json.dumps(environment, ensure_ascii=False)}]",
    ]
    if not entries:
        rows.append("packages = []")
    for name, version, wheel in entries:
        rows.extend(("", "[[packages]]", f'name = "{name}"', f'version = "{version}"'))
        if not wheel.direct:
            index = json.dumps(wheel.index_url or lock.index_url, ensure_ascii=False)
            rows.append(f"index = {index}")
        rows.extend((
            "[[packages.wheels]]",
            f'name = "{wheel.filename}"',
            f"url = {json.dumps(wheel.url, ensure_ascii=False)}",
            f'hashes = {{sha256 = "{wheel.sha256}"}}',
        ))
    return "\n".join(rows) + "\n"
