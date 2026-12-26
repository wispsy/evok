"""PyPI metadata fetcher and HTTP Range tail-reader for remote wheel ZIP central directories.

Implements PEP 658 direct metadata download, JSON and HTML Simple API queries,
and zero-download HTTP Range requests reading the ZIP Central Directory.
"""

from __future__ import annotations

import base64
import email.parser
import json
import os
import re
import struct
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

EOCD_SIGNATURE = b"PK\x05\x06"
CENTRAL_DIR_SIGNATURE = b"PK\x01\x02"
LOCAL_HEADER_SIGNATURE = b"PK\x03\x04"
_SIMPLE_JSON = "application/vnd.pypi.simple.v1+json"
_SIMPLE_HTML = "application/vnd.pypi.simple.v1+html"
_SIMPLE_ACCEPT = f"{_SIMPLE_JSON}, {_SIMPLE_HTML};q=0.9, text/html;q=0.8"


@dataclass
class ZipEntry:
    """Entry in a ZIP archive central directory."""

    filename: str
    compression_method: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int


@dataclass
class PackageMetadata:
    """Parsed package METADATA fields."""

    name: str
    version: str
    requires_python: str | None = None
    requires_dist: list[str] = field(default_factory=list)
    summary: str = ""
    raw_headers: dict[str, Any] = field(default_factory=dict)
    provides_extra: list[str] = field(default_factory=list)


def parse_metadata_bytes(content: bytes | str) -> PackageMetadata:
    """Parse RFC 822 format METADATA from a wheel."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    parser = email.parser.Parser()
    msg = parser.parsestr(text)

    name = msg.get("Name", "")
    version = msg.get("Version", "")
    requires_python = msg.get("Requires-Python")
    summary = msg.get("Summary", "")

    # Requires-Dist can occur multiple times
    requires_dist = msg.get_all("Requires-Dist", [])

    return PackageMetadata(
        name=name,
        version=version,
        requires_python=requires_python,
        requires_dist=requires_dist,
        summary=summary,
        raw_headers=dict(msg.items()),
        provides_extra=msg.get_all("Provides-Extra", []),
    )


def parse_zip_central_directory(tail_bytes: bytes, file_total_size: int) -> list[ZipEntry]:
    """Parse ZIP central directory from tail bytes of a remote or local archive."""
    eocd_pos = tail_bytes.rfind(EOCD_SIGNATURE)
    if eocd_pos == -1:
        raise ValueError("End of Central Directory (EOCD) signature not found in byte buffer")

    # Unpack EOCD: signature(4), disk(2), start_disk(2), records_disk(2), total_records(2),
    # size_cd(4), offset_cd(4), comment_len(2)
    eocd_data = tail_bytes[eocd_pos : eocd_pos + 22]
    if len(eocd_data) < 22:
        raise ValueError("Malformed EOCD record")

    _, _, _, _, total_records, _size_cd, offset_cd, _ = struct.unpack("<4sHHHHIIH", eocd_data)

    # Offset in tail_bytes where Central Directory starts
    # tail_bytes corresponds to [file_total_size - len(tail_bytes) : file_total_size]
    buffer_start_offset = file_total_size - len(tail_bytes)
    cd_start_in_buf = offset_cd - buffer_start_offset

    if cd_start_in_buf < 0 or cd_start_in_buf >= len(tail_bytes):
        raise ValueError("Central directory starts outside provided tail buffer (buffer too small)")

    entries: list[ZipEntry] = []
    idx = cd_start_in_buf

    for _ in range(total_records):
        if idx + 46 > len(tail_bytes):
            break
        header = tail_bytes[idx : idx + 46]
        if not header.startswith(CENTRAL_DIR_SIGNATURE):
            break

        (
            _,
            _,
            _,
            _,
            compression_method,
            _,
            _,
            _,
            compressed_size,
            uncompressed_size,
            filename_len,
            extra_len,
            comment_len,
            _,
            _,
            _,
            local_header_offset,
        ) = struct.unpack("<4sHHHHHHIIIHHHHHII", header)

        name_start = idx + 46
        name_end = name_start + filename_len
        filename = tail_bytes[name_start:name_end].decode("utf-8", errors="replace")

        entries.append(
            ZipEntry(
                filename=filename,
                compression_method=compression_method,
                compressed_size=compressed_size,
                uncompressed_size=uncompressed_size,
                local_header_offset=local_header_offset,
            )
        )

        idx = name_end + extra_len + comment_len

    return entries


def extract_metadata_from_payload(payload: bytes, compression_method: int) -> bytes:
    """Decompress or extract file content from local ZIP chunk."""
    # If starting at local header signature PK\x03\x04
    if payload.startswith(LOCAL_HEADER_SIGNATURE):
        # 30 bytes fixed header: 4s H H H H H I I I H H (11 fields)
        (
            _sig,
            _ver,
            _flags,
            _comp,
            _mod_t,
            _mod_d,
            _crc,
            _csize,
            _usize,
            fn_len,
            ex_len,
        ) = struct.unpack("<4sHHHHHIIIHH", payload[:30])
        data_offset = 30 + fn_len + ex_len
        payload = payload[data_offset:]

    if compression_method == 0:  # Stored
        return payload
    elif compression_method == 8:  # Deflate
        return zlib.decompress(payload, -zlib.MAX_WBITS)
    raise ValueError(f"Unsupported compression method: {compression_method}")


def _validate_index_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname
        or parsed.username is not None
        or (parsed.scheme != "https" and not (parsed.scheme == "http" and local))
    ):
        raise ValueError(
            "Index and wheel URLs must use HTTPS or loopback HTTP, without credentials"
        )


class _IndexRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, authorize):
        self.authorize = authorize

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_index_url(newurl)
        if req.type == "https" and urllib.parse.urlsplit(newurl).scheme != "https":
            raise ValueError("An HTTPS index URL redirected to an insecure URL")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and req.has_header("Authorization"):
            self.authorize(redirected)
        return redirected


def _request_scope(url: str) -> tuple[tuple[str, str | None, int], str]:
    parsed = urllib.parse.urlsplit(url)
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    origin = (parsed.scheme, parsed.hostname, port)
    path = urllib.parse.unquote(parsed.path)
    if "%" in path or "\\" in path or any(
        ord(character) < 32 for character in path
    ) or any(part in {".", ".."} for part in path.split("/")):
        path = ""
    return origin, path


class _SimpleHTML(HTMLParser):
    def __init__(self, project_url: str):
        super().__init__()
        self.project_url = project_url
        self.files = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        attrs = dict(attrs)
        href = attrs.get("href")
        if not href:
            return
        url = urllib.parse.urljoin(self.project_url, href)
        path = urllib.parse.urlsplit(url)
        filename = urllib.parse.unquote(path.path.rsplit("/", 1)[-1])
        if not filename or "/" in filename or "\\" in filename:
            return
        algorithm, _, digest = path.fragment.partition("=")
        metadata = attrs.get("data-core-metadata", attrs.get("data-dist-info-metadata")) or ""
        meta_algorithm, _, meta_digest = metadata.partition("=")
        self.files.append({
            "filename": filename,
            "url": url,
            "hashes": {algorithm: digest},
            "requires-python": attrs.get("data-requires-python"),
            "yanked": (attrs.get("data-yanked") or True) if "data-yanked" in attrs else False,
            "core-metadata": {meta_algorithm: meta_digest},
        })


class PyPISimpleClient:
    """Client for JSON and HTML Simple listings and their artifact metadata."""

    def __init__(self, index_url: str = "https://pypi.org/simple/") -> None:
        _validate_index_url(index_url)
        if urllib.parse.urlsplit(index_url).query or urllib.parse.urlsplit(index_url).fragment:
            raise ValueError("The Simple API base URL cannot contain a query or fragment")
        self.index_url = index_url.rstrip("/") + "/"
        self._credential_scope = _request_scope(self.index_url)
        self._opener = urllib.request.build_opener(_IndexRedirectHandler(self._authorize))

    def _authorize(self, request: urllib.request.Request) -> None:
        configured = os.environ.get("EVOK_INDEX_CREDENTIALS")
        if not configured:
            return
        origin, prefix = self._credential_scope
        request_origin, path = _request_scope(request.full_url)
        if not prefix or origin != request_origin or not path.startswith(prefix):
            return
        try:
            credentials = json.loads(configured)
            if not isinstance(credentials, dict):
                raise TypeError
            if self.index_url not in credentials:
                return
            entry = credentials[self.index_url]
            if not isinstance(entry, dict) or set(entry) != {"username", "password"}:
                raise ValueError
            username, password = entry["username"], entry["password"]
            if not isinstance(username, str) or not isinstance(password, str) or ":" in username:
                raise ValueError
            if not username or not password or any(ord(char) < 32 for char in username + password):
                raise ValueError
            value = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        except (TypeError, ValueError):
            raise ValueError("Invalid EVOK_INDEX_CREDENTIALS configuration") from None
        request.add_unredirected_header("Authorization", f"Basic {value}")

    def open_response(self, url: str, *, accept: str | None = None):
        """Open a response through the index client's URL and redirect policy."""
        _validate_index_url(url)
        headers = {"User-Agent": "evok"}
        if accept is not None:
            headers["Accept"] = accept
        request = urllib.request.Request(url, headers=headers)
        self._authorize(request)
        try:
            return self._opener.open(request, timeout=15)
        except urllib.error.HTTPError as error:
            if not request.has_header("Authorization"):
                raise
            raise urllib.error.HTTPError(
                request.full_url, error.code, "Index request failed", error.headers, error.fp
            ) from None

    def read(self, url: str, *, limit: int, accept: str | None = None) -> bytes:
        """Read a bounded response from the index or an artifact host."""
        with self.open_response(url, accept=accept) as response:
            return self._read_bounded(response, limit)

    @staticmethod
    def _read_bounded(response, limit: int) -> bytes:
        content = response.read(limit + 1)
        if len(content) > limit:
            raise ValueError(f"Index response exceeds {limit} bytes")
        return content

    def fetch_project_info(self, project_name: str) -> dict[str, Any]:
        """Fetch project release metadata, preferring a JSON Simple listing."""
        safe_name = re.sub(r"[-_.]+", "-", project_name).lower()
        url = f"{self.index_url}{safe_name}/"
        try:
            with self.open_response(url, accept=_SIMPLE_ACCEPT) as response:
                data = self._read_bounded(response, 16 * 1024**2)
                headers = getattr(response, "headers", None)
                media_type = headers.get("Content-Type", "") if headers else ""
                content_type = media_type.split(";", 1)[0].strip().lower()
                project_url = getattr(response, "url", url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise FileNotFoundError(f"Package '{project_name}' not found in the index") from e
            raise
        if content_type in (_SIMPLE_HTML, "text/html"):
            parser = _SimpleHTML(project_url)
            parser.feed(data.decode("utf-8"))
            parser.close()
            return {"files": parser.files}
        if content_type not in ("", _SIMPLE_JSON, "application/json"):
            raise ValueError(f"Unsupported Simple API content type for {safe_name}")
        result = json.loads(data)
        if not isinstance(result, dict) or not isinstance(result.get("files"), list):
            raise TypeError(f"Invalid Simple API response for {safe_name}")
        for entry in result["files"]:
            if isinstance(entry, dict) and isinstance(entry.get("url"), str):
                entry["url"] = urllib.parse.urljoin(project_url, entry["url"])
        return result

    def fetch_pep658_metadata(self, wheel_url: str) -> PackageMetadata:
        """Fetch PEP 658 metadata directly via {wheel_url}.metadata."""
        metadata_url = f"{wheel_url}.metadata"
        req = urllib.request.Request(
            metadata_url,
            headers={"User-Agent": "evok/0.1.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            content = resp.read()
            return parse_metadata_bytes(content)

    def fetch_wheel_tail_metadata(self, wheel_url: str, tail_size: int = 65536) -> PackageMetadata:
        """Fetch METADATA from a remote wheel using HTTP Range requests."""
        # Step 1: Head or Range request to get total length and Central Directory
        req_tail = urllib.request.Request(
            wheel_url,
            headers={
                "Range": f"bytes=-{tail_size}",
                "User-Agent": "evok/0.1.0",
            },
        )
        with urllib.request.urlopen(req_tail, timeout=10) as resp:
            tail_bytes = resp.read()
            content_range = resp.headers.get("Content-Range", "")
            # e.g., 'bytes 1000-1099/1100'
            total_size = (
                int(content_range.split("/")[-1]) if "/" in content_range else len(tail_bytes)
            )

        entries = parse_zip_central_directory(tail_bytes, total_size)
        metadata_entry = None
        for entry in entries:
            if entry.filename.endswith(".dist-info/METADATA"):
                metadata_entry = entry
                break

        if not metadata_entry:
            raise ValueError(f"No .dist-info/METADATA found in wheel: {wheel_url}")

        # Step 2: Request byte range containing the METADATA entry
        start_byte = metadata_entry.local_header_offset
        # Max local header size (30 bytes + 256 path + extra) + compressed size
        end_byte = start_byte + 30 + 512 + metadata_entry.compressed_size
        req_entry = urllib.request.Request(
            wheel_url,
            headers={
                "Range": f"bytes={start_byte}-{end_byte}",
                "User-Agent": "evok/0.1.0",
            },
        )
        with urllib.request.urlopen(req_entry, timeout=10) as resp:
            payload = resp.read()
            uncompressed = extract_metadata_from_payload(payload, metadata_entry.compression_method)
            return parse_metadata_bytes(uncompressed)
