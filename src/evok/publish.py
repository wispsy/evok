"""Plan and verify a local wheel and source distribution for publication."""

import hashlib
import os
import re
import stat
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from evok.declared_build import _sdist_metadata
from evok.filesystem import is_redirect, open_regular
from evok.index import _wheel_metadata
from evok.metadata import _request_scope, _validate_index_url, parse_metadata_bytes
from evok.pep440 import BitPackedVersion, SpecifierSet
from evok.project import Project
from evok.resolver import Requirement, canonical_name
from evok.wheel_install import plan_wheel_install


def plan_publish(project: Project, directory: Path, publish_url: str) -> dict:
    """Return a report about the exact local bytes selected for a publish plan."""
    _validate_index_url(publish_url)
    location = urlsplit(publish_url)
    _request_scope(publish_url)
    if location.query or location.fragment or any(char.isspace() for char in publish_url):
        raise ValueError("Publish URL must have no query, fragment, or whitespace")
    if not project.name or not project.version:
        raise ValueError("Publish planning requires a static project name and version")
    name = canonical_name(project.name)
    version = BitPackedVersion(project.version)
    if is_redirect(directory):
        raise ValueError("Publish directory must be a real directory")
    wheels = list(directory.glob("*.whl"))
    sources = list(directory.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sources) != 1:
        raise ValueError("Publish planning requires exactly one wheel and one .tar.gz sdist")
    wheel, source = wheels[0], sources[0]
    source_name, separator, source_version = source.name.removesuffix(".tar.gz").rpartition("-")
    if not separator or canonical_name(source_name) != name or BitPackedVersion(source_version) != version:
        raise ValueError("Source filename differs from the selected project")

    records = []
    for kind, artifact in (("wheel", wheel), ("sdist", source)):
        with os.fdopen(open_regular(artifact), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(f"Expected a regular {kind} file")
            try:
                if kind == "wheel":
                    content = stream.read()
                    plan_wheel_install(directory, artifact.name, content)
                    metadata = _wheel_metadata(content)
                    sha256 = hashlib.sha256(content).hexdigest()
                else:
                    metadata = _sdist_metadata(artifact, stream=stream)
                    stream.seek(0)
                    sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
            except (KeyError, tarfile.TarError, zipfile.BadZipFile) as error:
                raise ValueError(f"Invalid {kind} archive: {artifact.name}") from error
            after = os.fstat(stream.fileno())
            if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                before.st_size, before.st_mtime_ns, before.st_ctime_ns
            ):
                raise ValueError(f"Artifact changed during verification: {artifact.name}")

        parsed = parse_metadata_bytes(metadata)
        if canonical_name(parsed.name) != name or BitPackedVersion(parsed.version) != version:
            raise ValueError(f"{kind} metadata differs from the selected project")
        if not re.fullmatch(r"\d+\.\d+", parsed.raw_headers.get("Metadata-Version", "")):
            raise ValueError(f"{kind} lacks a valid Metadata-Version")
        if parsed.requires_python:
            SpecifierSet(parsed.requires_python)
        if any(Requirement.parse(value).url is not None for value in parsed.requires_dist):
            raise ValueError(f"{kind} has a direct URL dependency")
        records.append({
            "kind": kind, "filename": artifact.name, "bytes": before.st_size, "sha256": sha256,
        })
    return {
        "schema": 1,
        "distribution": name,
        "version": project.version,
        "publish_url": publish_url,
        "artifacts": records,
    }
