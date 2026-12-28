"""Verify and explicitly upload a local wheel and source distribution."""

import base64
import hashlib
import http.client
import os
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from contextlib import ExitStack
from email.message import Message
from email.parser import Parser
from pathlib import Path
from urllib.parse import SplitResult, urlsplit
from uuid import uuid4

from evok.declared_build import _sdist_metadata
from evok.filesystem import is_redirect, open_regular
from evok.index import _wheel_metadata
from evok.metadata import _request_scope, _validate_index_url
from evok.pep440 import BitPackedVersion, SpecifierSet
from evok.project import Project
from evok.resolver import Requirement, canonical_name
from evok.wheel_install import plan_wheel_install

_UPLOAD_FIELDS = {
    "metadata-version", "name", "version", "platform", "supported-platform", "summary",
    "description", "keywords", "home-page", "author", "author-email", "license", "download-url",
    "classifier", "requires", "provides", "obsoletes", "maintainer", "maintainer-email",
    "requires-dist", "provides-dist", "obsoletes-dist", "requires-python", "requires-external",
    "project-url", "provides-extra", "description-content-type", "dynamic",
    "license-expression", "license-file", "import-name", "import-namespace",
}
_PLURAL_FIELDS = {
    "classifier": "classifiers",
    "project-url": "project_urls",
    "license-file": "license_file",
}


def _validate_metadata(metadata: bytes, kind: str, name: str, version: BitPackedVersion) -> Message:
    headers = Parser().parsestr(metadata.decode("utf-8"))
    if headers.defects or headers.is_multipart():
        raise ValueError(f"Invalid {kind} core metadata")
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
    return headers


def plan_publish(project: Project, directory: Path, publish_url: str) -> dict:
    """Return a report about the exact local bytes selected for a publish plan."""
    plan, _ = _inspect_publish(project, directory, publish_url)
    return plan


def _publish_location(publish_url: str) -> SplitResult:
    _validate_index_url(publish_url)
    location = urlsplit(publish_url)
    _, path = _request_scope(publish_url)
    if re.search(r"[\s\x00-\x1f\x7f?#]", publish_url):
        raise ValueError("Publish URL must have no query, fragment, or whitespace")
    if location.path and (not path or path.startswith("//")):
        raise ValueError("Invalid publish URL path")
    return location


def _inspect_publish(
    project: Project, directory: Path, publish_url: str, snapshot: Path | None = None,
) -> tuple[dict, list[Message]]:
    _publish_location(publish_url)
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
    if (
        not separator or not re.fullmatch(r"[A-Za-z0-9_.-]+", source_name)
        or not re.fullmatch(r"[A-Za-z0-9_.!+]+", source_version)
        or canonical_name(source_name) != name or BitPackedVersion(source_version) != version
    ):
        raise ValueError("Source filename differs from the selected project")

    records = []
    metadata_headers = []
    for kind, artifact in (("wheel", wheel), ("sdist", source)):
        with ExitStack() as files:
            original = files.enter_context(os.fdopen(open_regular(artifact), "rb"))
            before = os.fstat(original.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(f"Expected a regular {kind} file")
            stream = original
            if snapshot is not None:
                stream = files.enter_context((snapshot / artifact.name).open("x+b"))
                shutil.copyfileobj(original, stream)
                if stream.tell() != before.st_size:
                    raise ValueError(f"Artifact changed during verification: {artifact.name}")
                stream.seek(0)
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
            after = os.fstat(original.fileno())
            if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                before.st_size, before.st_mtime_ns, before.st_ctime_ns
            ):
                raise ValueError(f"Artifact changed during verification: {artifact.name}")

        metadata_headers.append(_validate_metadata(metadata, kind, name, version))
        records.append({
            "kind": kind, "filename": artifact.name, "bytes": before.st_size, "sha256": sha256,
        })
    return {
        "schema": 1,
        "distribution": name,
        "version": project.version,
        "publish_url": publish_url,
        "artifacts": records,
    }, metadata_headers


def _multipart_prefix(boundary: str, artifact: dict, metadata: Message) -> bytes:
    filename = artifact["filename"]
    wheel = artifact["kind"] == "wheel"
    fields = [
        (":action", "file_upload"),
        ("protocol_version", "1"),
        ("sha256_digest", artifact["sha256"]),
        ("filetype", "bdist_wheel" if wheel else "sdist"),
        ("pyversion", filename.rsplit("-", 3)[1] if wheel else "source"),
    ]
    description = metadata.get_payload()
    for key, value in metadata.items():
        key = key.lower()
        if key in _UPLOAD_FIELDS and (key != "description" or not description):
            fields.append((_PLURAL_FIELDS.get(key, key.replace("-", "_")), value))
    if description:
        fields.append(("description", description))
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
        for key, value in fields
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="content"; filename="{filename}"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n'
    )
    return "".join(parts).encode("utf-8")


def upload_publish(project: Project, directory: Path, publish_url: str) -> dict:
    """Upload verified snapshots to one legacy endpoint with an explicit API token."""
    endpoint = _publish_location(publish_url)
    token = os.environ.get("EVOK_PUBLISH_TOKEN", "")
    if not re.fullmatch(r"[!-~]+", token):
        raise ValueError("--upload requires a valid EVOK_PUBLISH_TOKEN")
    authorization = base64.b64encode(f"__token__:{token}".encode("ascii")).decode("ascii")
    connect = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
    with tempfile.TemporaryDirectory(prefix="evok-publish-") as temporary:
        snapshot = Path(temporary)
        plan, metadata = _inspect_publish(project, directory, publish_url, snapshot)
        accepted = []
        for artifact, headers in zip(plan["artifacts"], metadata, strict=True):
            filename = artifact["filename"]
            boundary = uuid4().hex
            prefix = _multipart_prefix(boundary, artifact, headers)
            suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
            connection = connect(endpoint.hostname, endpoint.port, timeout=60)
            try:
                with (snapshot / filename).open("rb") as stream:
                    connection.putrequest("POST", endpoint.path or "/")
                    connection.putheader("Authorization", f"Basic {authorization}")
                    connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
                    connection.putheader(
                        "Content-Length", str(len(prefix) + artifact["bytes"] + len(suffix)),
                    )
                    connection.endheaders()
                    connection.send(prefix)
                    connection.send(stream)
                    connection.send(suffix)
                    with connection.getresponse() as response:
                        status = response.status
            except (OSError, http.client.HTTPException, UnicodeError):
                raise ValueError(
                    f"Upload outcome unknown for {filename}. "
                    f"Confirmed uploads: {', '.join(accepted) or 'none'}. Check the index before retrying."
                ) from None
            finally:
                connection.close()
            if not 200 <= status < 300:
                raise ValueError(
                    f"Upload of {filename} returned HTTP {status}. "
                    f"Confirmed uploads: {', '.join(accepted) or 'none'}. Check the index before retrying."
                )
            accepted.append(filename)
        return plan | {"uploaded": accepted}
