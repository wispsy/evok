"""Plan and verify a local wheel and source distribution for publication."""

import hashlib
import os
import re
import stat
import tarfile
import zipfile
from email.parser import Parser
from pathlib import Path
from urllib.parse import urlsplit

from evok.declared_build import _sdist_metadata
from evok.filesystem import is_redirect, open_regular
from evok.index import _wheel_metadata
from evok.metadata import _request_scope, _validate_index_url
from evok.pep440 import BitPackedVersion, SpecifierSet
from evok.project import Project
from evok.resolver import Requirement, canonical_name
from evok.wheel_install import plan_wheel_install


def _validate_metadata(metadata: bytes, kind: str, name: str, version: BitPackedVersion) -> None:
    headers = Parser().parsestr(metadata.decode("utf-8"), headersonly=True)
    required = ("Metadata-Version", "Name", "Version")
    for field in required:
        if len(headers.get_all(field, ())) != 1:
            raise ValueError(f"{kind} must declare {field} exactly once")

    metadata_version = headers["Metadata-Version"]
    if not re.fullmatch(r"[12]\.[0-9]+", metadata_version):
        raise ValueError(f"{kind} lacks a supported Metadata-Version")
    dynamic = {field.strip().lower() for field in headers.get_all("Dynamic", ())}
    if dynamic.intersection(field.lower() for field in required):
        raise ValueError(f"{kind} cannot mark project identity or Metadata-Version as Dynamic")

    if canonical_name(headers["Name"]) != name or BitPackedVersion(headers["Version"]) != version:
        raise ValueError(f"{kind} metadata differs from the selected project")
    python_requirements = headers.get_all("Requires-Python", ())
    if len(python_requirements) > 1:
        raise ValueError(f"{kind} declares Requires-Python more than once")
    if python_requirements:
        requirement, = python_requirements
        if not requirement.strip():
            raise ValueError(f"{kind} has an empty Requires-Python")
        SpecifierSet(requirement)
    if any(Requirement.parse(value).url is not None for value in headers.get_all("Requires-Dist", ())):
        raise ValueError(f"{kind} has a direct URL dependency")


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

        _validate_metadata(metadata, kind, name, version)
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
