"""Inspect and install verified wheel payloads into a virtual environment."""

from __future__ import annotations

import base64
import configparser
import csv
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import stat
import sys
import sysconfig
import unicodedata
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from importlib.resources import files as resources
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from evok.filesystem import is_redirect, validate_windows_component
from evok.metadata import _validate_index_url, parse_metadata_bytes
from evok.pep440 import BitPackedVersion
from evok.resolver import canonical_name
from evok.venv_paths import python_path
from evok.wheel_tags import HostTags, WheelName

_MAX_EXPANDED = 512 * 1024**2
_MAX_ENTRIES = 20_000
_MAX_CONTROL = 8 * 1024**2
_HASHES = {"sha256", "sha384", "sha512"}
_DOTTED = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_ENTRY_POINT = re.compile(rf"(?P<module>{_DOTTED})\s*:\s*(?P<attribute>{_DOTTED})(?:\s*\[[^]]*\])?")


@dataclass(frozen=True)
class WheelInstallFile:
    destination: PurePosixPath
    source: str | None
    executable: bool = False
    generated: bytes | None = None


@dataclass(frozen=True)
class WheelInstallPlan:
    environment: Path
    sha256: str
    files: tuple[WheelInstallFile, ...]
    record: PurePosixPath
    library: PurePosixPath


def _parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if any(part in {"", ".", ".."} or any(char in part for char in "\\\0\r\n:") for part in parts):
        raise ValueError(f"Invalid wheel path: {path!r}")
    if os.name == "nt":
        for part in parts:
            validate_windows_component(part)
    return parts


def _archive_files(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    entries = archive.infolist()
    if len(entries) > _MAX_ENTRIES or sum(info.file_size for info in entries) > _MAX_EXPANDED:
        raise ValueError("Wheel exceeds expanded size or file count limits")
    files = {}
    seen = set()
    for info in entries:
        if info.filename != info.orig_filename:
            raise ValueError("Wheel contains an invalid archive member name")
        name = info.filename.removesuffix("/") if info.is_dir() else info.filename
        _parts(name)
        file_type = stat.S_IFMT(info.external_attr >> 16)
        if name in seen or file_type not in {0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG}:
            raise ValueError(f"Duplicate or unsupported wheel member: {name}")
        seen.add(name)
        if not info.is_dir():
            files[name] = info
    return files


def _read_control(archive: zipfile.ZipFile, filename: str) -> bytes:
    try:
        member = archive.getinfo(filename)
    except KeyError as error:
        raise ValueError(f"Wheel is missing {filename}") from error
    if member.file_size > _MAX_CONTROL:
        raise ValueError(f"Wheel metadata exceeds the size limit: {filename}")
    return archive.read(member)


def _encoded_hash(digest: bytes) -> str:
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _verify_record(archive, files, record):
    rows = {}
    try:
        for row in csv.reader(
            io.StringIO(_read_control(archive, record).decode("utf-8"), newline=""), strict=True
        ):
            if len(row) != 3 or row[0] in rows:
                raise ValueError("Invalid or duplicate wheel RECORD row")
            rows[row[0]] = (row[1], row[2])
    except csv.Error as error:
        raise ValueError("Invalid wheel RECORD") from error
    if set(rows) != files.keys() or rows.get(record) != ("", ""):
        raise ValueError("Wheel RECORD does not cover the archive files")
    for name, info in files.items():
        if name == record:
            continue
        digest, size = rows[name]
        algorithm, _, encoded = digest.partition("=")
        if algorithm not in _HASHES or size != str(info.file_size):
            raise ValueError(f"Invalid wheel RECORD hash or size for {name}")
        with archive.open(info) as stream:
            if _encoded_hash(hashlib.file_digest(stream, algorithm).digest()) != encoded:
                raise ValueError(f"Wheel RECORD hash mismatch for {name}")


def _schemes(environment: Path, wheel: WheelName) -> dict[str, PurePosixPath]:
    paths = sysconfig.get_paths(
        "venv", vars={"base": str(environment), "platbase": str(environment)}
    )
    schemes = {
        key: PurePosixPath(Path(paths[key]).relative_to(environment))
        for key in ("purelib", "platlib", "scripts", "data")
    }
    schemes["headers"] = PurePosixPath(
        "include",
        "site",
        f"python{sys.version_info.major}.{sys.version_info.minor}",
        canonical_name(wheel.distribution),
    )
    return schemes


def _launcher(python: Path) -> bytes:
    path = str(python)
    if "\n" in path or "\r" in path:
        raise ValueError("An environment interpreter path cannot contain a newline")
    simple = b"#!" + os.fsencode(path) + b"\n"
    if not any(char.isspace() for char in path) and len(simple) <= 127:
        return simple
    return f"#!/bin/sh\n'''exec' {shlex.quote(path)} \"$0\" \"$@\"\n' '''\n".encode()


def _python_script(environment, target, source, body, *, gui):
    if os.name != "nt":
        return WheelInstallFile(target, source, True, _launcher(python_path(environment)) + body)
    architecture = sysconfig.get_platform().removeprefix("win-")
    if architecture not in {"amd64", "arm64"}:
        raise ValueError(f"No native entry point launcher for Windows Python on {architecture}")
    mode = "windows" if gui else "console"
    stub = resources("evok").joinpath("_launchers", f"{architecture}-{mode}.exe").read_bytes()
    executable = io.BytesIO(stub)
    executable.seek(0, io.SEEK_END)
    with zipfile.ZipFile(executable, "w") as script:
        script.writestr(zipfile.ZipInfo("__main__.py"), body)
    name = target.name
    if source and target.suffix.lower() in {".py", ".pyw"}:
        name = target.stem
    if not name.lower().endswith(".exe"):
        name += ".exe"
    return WheelInstallFile(target.with_name(name), source, True, executable.getvalue())


def _entry_scripts(archive, dist_info, schemes, environment):
    source = dist_info + "/entry_points.txt"
    if source not in archive.namelist():
        return
    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    parser.optionxform = str
    try:
        parser.read_string(_read_control(archive, source).decode("utf-8"))
    except configparser.Error as error:
        raise ValueError("Invalid wheel entry_points.txt") from error
    if parser.defaults():
        raise ValueError("Wheel entry points cannot use default values")
    for group in ("console_scripts", "gui_scripts"):
        if group not in parser:
            continue
        for name, declaration in parser[group].items():
            match = _ENTRY_POINT.fullmatch(declaration)
            if len(_parts(name)) != 1 or match is None:
                raise ValueError(f"Invalid wheel entry point: {name}")
            attributes = match["attribute"].split(".")
            body = (
                "import sys\nfrom importlib import import_module\n"
                f"entry = import_module({match['module']!r})\n"
                f"for name in {attributes!r}:\n    entry = getattr(entry, name)\n"
                "sys.exit(entry())\n"
            ).encode()
            yield _python_script(
                environment, schemes["scripts"] / name, None, body, gui=group == "gui_scripts"
            )


def _destinations(files, record):
    def key(path):
        text = path.as_posix()
        if sys.platform == "darwin":
            return unicodedata.normalize("NFC", text).casefold()
        return text.casefold() if os.name == "nt" else text

    destinations = [item.destination for item in files] + [record]
    names = {key(path) for path in destinations}
    if len(names) != len(destinations):
        raise ValueError("Wheel installation paths collide")
    directories = set()
    spellings = {}
    for path in destinations:
        _parts(path.as_posix())
        top = key(PurePosixPath(path.parts[0]))
        if top.startswith(".evok-") or top in {".activate-venv", ".evok"}:
            raise ValueError(f"Wheel destination is reserved: {path}")
        for parent in path.parents:
            if parent == PurePosixPath("."):
                continue
            if key(parent) in names:
                raise ValueError(
                    f"Wheel installation path is both a directory and a file: {parent}"
                )
            if os.name == "nt" and spellings.setdefault(key(parent), parent) != parent:
                raise ValueError(f"Wheel installation directories collide: {parent}")
            directories.add(parent)
    return destinations, sorted(directories, key=lambda path: (len(path.parts), path))


def plan_wheel_install(
    environment: Path | str,
    filename: str,
    content: bytes,
    *,
    origin: str | None = None,
    origin_sha256: str | None = None,
    editable_root: Path | None = None,
    directory_origin: bool = False,
    git_commit: str | None = None,
) -> WheelInstallPlan:
    """Verify a wheel and describe each file placement before changing the environment."""
    name = WheelName.parse(filename)
    host = HostTags.current()
    if name is None or host.preference(name.tags) is None:
        raise ValueError(f"Wheel is incompatible with this interpreter: {filename}")
    if directory_origin and (origin is None or urlsplit(origin).scheme != "file" or origin_sha256):
        raise ValueError("A local directory origin requires a file URI")
    if origin is not None:
        location = urlsplit(origin)
        if location.scheme == "file":
            if location.netloc or location.query or location.fragment or not location.path.startswith("/"):
                raise ValueError("A local wheel origin must be an absolute file URI")
        else:
            _validate_index_url(origin)
        if editable_root is not None:
            raise ValueError("A wheel cannot have both archive and editable origins")
    if origin_sha256 is not None and (origin is None or not re.fullmatch(r"[a-f0-9]{64}", origin_sha256)):
        raise ValueError("An archive origin digest requires an origin URL and a SHA256")
    if git_commit is not None and (
        origin is None or directory_origin or origin_sha256 is not None
        or location.scheme not in ("file", "https") or not re.fullmatch(r"[a-f0-9]{40}", git_commit)
    ):
        raise ValueError("A Git origin requires an HTTPS or file URL and a full commit ID")
    digest = hashlib.sha256(content).hexdigest()
    root = Path(environment).resolve()
    schemes = _schemes(root, name)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        entries = _archive_files(archive)
        dist_infos = {
            path.split("/", 1)[0]
            for path in entries
            if path.split("/", 1)[0].endswith(".dist-info")
        }
        if len(dist_infos) != 1:
            raise ValueError("Wheel must have one .dist-info directory")
        dist_info = dist_infos.pop()
        stem = dist_info.removesuffix(".dist-info")
        distribution, _, version = stem.rpartition("-")
        metadata = parse_metadata_bytes(_read_control(archive, dist_info + "/METADATA"))
        if (
            canonical_name(distribution) != canonical_name(name.distribution)
            or canonical_name(metadata.name) != canonical_name(name.distribution)
            or BitPackedVersion(version) != BitPackedVersion(name.version)
            or BitPackedVersion(metadata.version) != BitPackedVersion(name.version)
        ):
            raise ValueError(f"Wheel metadata identity differs from {filename}")
        headers = BytesParser().parsebytes(_read_control(archive, dist_info + "/WHEEL"))
        if not re.fullmatch(r"1\.\d+", headers.get("Wheel-Version", "")):
            raise ValueError("Unsupported Wheel-Version")
        pure = headers.get("Root-Is-Purelib", "").lower()
        if pure not in {"true", "false"}:
            raise ValueError("Wheel must declare Root-Is-Purelib")
        declared_tags = set(headers.get_all("Tag", ()))
        if not any("-".join(tag) in declared_tags and host.preference((tag,)) for tag in name.tags):
            raise ValueError("Wheel tags do not match a supported filename tag")
        library = schemes["purelib" if pure == "true" else "platlib"]
        original_record = dist_info + "/RECORD"
        for signature in (original_record + ".jws", original_record + ".p7s"):
            entries.pop(signature, None)
        _verify_record(archive, entries, original_record)

        files = []
        for path, info in entries.items():
            if path in {original_record, dist_info + "/INSTALLER", dist_info + "/direct_url.json"}:
                continue
            first, *parts = _parts(path)
            executable = bool(info.external_attr >> 16 & 0o111)
            if first.endswith(".data"):
                if first != stem + ".data" or len(parts) < 2 or parts[0] not in schemes:
                    raise ValueError(f"Unsupported wheel data destination: {path}")
                scheme, *relative = parts
                target = schemes[scheme].joinpath(*relative)
                if scheme == "scripts":
                    executable = True
                    with archive.open(info) as script:
                        first_line = script.readline(16)
                        shebang = first_line.rstrip(b"\r\n")
                        if shebang in {b"#!python", b"#!pythonw"}:
                            if info.file_size > _MAX_CONTROL:
                                raise ValueError(f"Wheel script exceeds the rewrite limit: {path}")
                            files.append(_python_script(
                                root, target, path, script.read(), gui=shebang == b"#!pythonw"
                            ))
                            continue
            else:
                target = library / path
            files.append(WheelInstallFile(target, path, executable))
        files.extend(_entry_scripts(archive, dist_info, schemes, root))
        files.append(WheelInstallFile(library / dist_info / "INSTALLER", None, generated=b"evok\n"))
        provenance = None
        if git_commit is not None:
            provenance = {"url": origin, "vcs_info": {"vcs": "git", "commit_id": git_commit}}
        elif origin is not None:
            provenance = (
                {"url": origin, "dir_info": {}} if directory_origin
                else {"url": origin, "archive_info": {"hashes": {"sha256": origin_sha256 or digest}}}
            )
        elif editable_root is not None:
            provenance = {"url": editable_root.resolve().as_uri(), "dir_info": {"editable": True}}
        if provenance is not None:
            files.append(
                WheelInstallFile(
                    library / dist_info / "direct_url.json",
                    None,
                    generated=json.dumps(provenance).encode(),
                )
            )
    record = library / original_record
    _destinations(files, record)
    return WheelInstallPlan(root, digest, tuple(files), record, library)


def execute_wheel_install(plan: WheelInstallPlan, content: bytes) -> None:
    """Apply a verified plan with exclusive file creation and installed RECORD hashes."""
    if hashlib.sha256(content).hexdigest() != plan.sha256:
        raise ValueError("Wheel archive changed after planning")
    if not (plan.environment / "pyvenv.cfg").is_file():
        raise ValueError("Wheel installation requires a virtual environment")
    destinations, directories = _destinations(plan.files, plan.record)
    for path in directories:
        directory = plan.environment / path
        if is_redirect(directory) or (directory.exists() and not directory.is_dir()):
            raise ValueError(f"Wheel cannot use existing directory path: {directory}")
        if (
            os.name == "nt" and directory.exists()
            and directory.resolve().name.casefold() != directory.name.casefold()
        ):
            raise ValueError(f"Wheel cannot use an aliased directory path: {directory}")
    for path in destinations:
        target = plan.environment / path
        if target.exists() or is_redirect(target):
            raise ValueError(f"Wheel would overwrite an existing file: {target}")
    created = []
    written = []
    rows = []
    try:
        for path in directories:
            directory = plan.environment / path
            if not directory.exists():
                directory.mkdir()
                created.append(directory)
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            for item in plan.files:
                target = plan.environment / item.destination
                source = (
                    io.BytesIO(item.generated)
                    if item.generated is not None
                    else archive.open(item.source)
                )
                digest = hashlib.sha256()
                size = 0
                with source, target.open("xb") as stream:
                    written.append(target)
                    while chunk := source.read(1024**2):
                        stream.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                if item.executable:
                    target.chmod(0o755)
                rows.append(
                    (
                        posixpath.relpath(item.destination, plan.library),
                        "sha256=" + _encoded_hash(digest.digest()),
                        str(size),
                    )
                )
        record = plan.environment / plan.record
        with record.open("x", encoding="utf-8", newline="") as stream:
            written.append(record)
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerows(sorted(rows))
            writer.writerow((posixpath.relpath(plan.record, plan.library), "", ""))
    except BaseException:
        for target in reversed(written):
            target.unlink(missing_ok=True)
        for directory in reversed(created):
            directory.rmdir()
        raise
