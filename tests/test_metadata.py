import io
import json
import threading
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

from evok.metadata import (
    PyPISimpleClient,
    extract_metadata_from_payload,
    parse_metadata_bytes,
    parse_zip_central_directory,
)


@contextmanager
def _http_server(routes):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            status, headers, body = routes[self.path]
            self.send_response(status, body if status == 401 else None)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


def test_index_credentials_are_scoped_to_selected_url_and_redirects(monkeypatch):
    with _http_server({"/simple/pkg/": (200, {}, "external")}) as (other, external):
        routes = {
            "/simple/pkg/": (302, {"Location": "/simple/listing/"}, ""),
            "/simple/listing/": (200, {"Content-Type": "text/html"}, "<html></html>"),
            "/simple/package.whl": (200, {}, "artifact"),
            "/simple/outside": (302, {"Location": "/unrelated"}, ""),
            "/simple/external": (302, {"Location": f"{other}/simple/pkg/"}, ""),
            "/unrelated": (200, {}, "outside"),
            "/simple/denied/": (401, {}, "sample-secret"),
            "/another/file": (200, {}, "other index"),
        }
        with _http_server(routes) as (server, requests):
            base = f"{server}/simple/"
            monkeypatch.setenv("EVOK_INDEX_CREDENTIALS", json.dumps({
                base: {"username": "example", "password": "sample-secret"},
            }))
            client = PyPISimpleClient(base)
            assert client.fetch_project_info("pkg") == {"files": []}
            assert client.read(base + "package.whl", limit=32) == b"artifact"
            assert client.read(base + "outside", limit=32) == b"outside"
            assert client.read(base + "external", limit=32) == b"external"
            unselected = PyPISimpleClient(f"{server}/another/")
            assert unselected.read(unselected.index_url + "file", limit=32) == b"other index"
            with pytest.raises(HTTPError, match="Index request failed") as denied:
                client.fetch_project_info("denied")
            assert denied.value.code == 401 and "sample-secret" not in str(denied.value)
            denied.value.close()

    assert [path for path, auth in requests if auth == "Basic ZXhhbXBsZTpzYW1wbGUtc2VjcmV0"] == [
        "/simple/pkg/", "/simple/listing/", "/simple/package.whl", "/simple/outside",
        "/simple/external", "/simple/denied/",
    ]
    assert [(path, auth) for path, auth in requests if path in {"/unrelated", "/another/file"}] == [
        ("/unrelated", None), ("/another/file", None),
    ]
    assert external == [("/simple/pkg/", None)]


def test_parse_metadata_bytes() -> None:
    raw = """Metadata-Version: 2.1
Name: example-pkg
Version: 2.4.1
Summary: An example package
Requires-Python: >=3.10
Requires-Dist: requests>=2.28
Requires-Dist: pydantic<3.0
"""
    meta = parse_metadata_bytes(raw)
    assert meta.name == "example-pkg"
    assert meta.version == "2.4.1"
    assert meta.requires_python == ">=3.10"
    assert "requests>=2.28" in meta.requires_dist
    assert "pydantic<3.0" in meta.requires_dist
    assert meta.summary == "An example package"


def test_zip_central_directory_parsing_and_extraction(tmp_path: Path) -> None:
    # Build in-memory zip archive
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pkg/__init__.py", "print('hello')\n")
        zf.writestr("pkg-1.0.0.dist-info/METADATA", "Name: pkg\nVersion: 1.0.0\n")

    full_bytes = buf.getvalue()
    total_size = len(full_bytes)

    # Simulate tail request buffer
    tail_size = min(total_size, 4096)
    tail_bytes = full_bytes[-tail_size:]

    entries = parse_zip_central_directory(tail_bytes, total_size)
    assert len(entries) == 2
    filenames = [e.filename for e in entries]
    assert "pkg/__init__.py" in filenames
    assert "pkg-1.0.0.dist-info/METADATA" in filenames

    # Find metadata entry and extract payload directly
    meta_entry = next(e for e in entries if e.filename.endswith("METADATA"))
    payload = full_bytes[
        meta_entry.local_header_offset : meta_entry.local_header_offset
        + 30
        + 100
        + meta_entry.compressed_size
    ]

    extracted = extract_metadata_from_payload(payload, meta_entry.compression_method)
    meta = parse_metadata_bytes(extracted)
    assert meta.name == "pkg"
    assert meta.version == "1.0.0"
