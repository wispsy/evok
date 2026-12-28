import base64
import hashlib
import io
import json
import shutil
import tarfile
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from evok.cli import main


@pytest.fixture
def publish_project(tmp_path):
    assert main(["init", str(tmp_path), "--name", "sample-project"]) == 0
    assert main(["build", str(tmp_path)]) == 0
    return tmp_path


@pytest.fixture
def upload_endpoint():
    requests = []
    replies = []

    class UploadHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            content_type = self.headers["Content-Type"].encode("ascii")
            form = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + content_type + b"\r\n\r\n" + body
            )
            requests.append((self.path, self.headers["Authorization"], tuple(form.iter_parts())))
            status, after_read = replies[len(requests) - 1]
            if after_read is not None:
                after_read()
            if status is None:
                return
            self.send_response(status, "fixture-private-response")
            self.send_header("Location", "/forwarded/")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), UploadHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/legacy/", requests, replies
        finally:
            server.shutdown()
            thread.join()


def test_publish_dry_run_reports_verified_artifacts(publish_project, capsys, wheel_index):
    capsys.readouterr()
    url = wheel_index.url
    args = ["publish", str(publish_project), "--dry-run", "--publish-url", url]
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["distribution"] == "sample-project"
    assert plan["version"] == "0.1.0"
    assert plan["publish_url"] == url
    assert [artifact["kind"] for artifact in plan["artifacts"]] == ["wheel", "sdist"]
    for artifact in plan["artifacts"]:
        data = (publish_project / "dist" / artifact["filename"]).read_bytes()
        assert artifact["bytes"] == len(data)
        assert artifact["sha256"] == hashlib.sha256(data).hexdigest()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == plan
    assert not wheel_index.requests
    with pytest.raises(SystemExit) as exc:
        main(["publish", str(publish_project), "--publish-url", url])
    assert exc.value.code == 2
    assert not wheel_index.requests


def test_publish_dry_run_rejects_stale_and_corrupt_artifacts(publish_project, capsys):
    args = ["publish", str(publish_project), "--dry-run"]
    dist = publish_project / "dist"
    wheel, = dist.glob("*.whl")
    duplicate = dist / wheel.name.replace("-0.1.0-", "-0.0.9-")
    shutil.copyfile(wheel, duplicate)
    assert main(args) == 1
    assert "exactly one wheel" in capsys.readouterr().err
    duplicate.unlink()
    wheel.write_bytes(b"not a wheel")
    assert main(args) == 1
    assert "Invalid wheel archive" in capsys.readouterr().err
    assert main([*args, "--publish-url", "http://example.invalid/legacy/"]) == 1
    assert "HTTPS or loopback HTTP" in capsys.readouterr().err


@pytest.mark.parametrize(("extra", "message"), [
    (b"nAmE: sample-project", "must declare Name exactly once"),
    (b"metadata-version: 2.4", "must declare Metadata-Version exactly once"),
    (b"Requires-Python: >=3.11\nrequires-python: >=3.12", "Requires-Python more than once"),
    (b"Requires-Python:", "empty Requires-Python"),
    (b"Requires-Python: >=3.\xc3\xa9", "Invalid"),
    (b"Dynamic: Version", "cannot mark project identity"),
    (b"Requires-Dist: base\nRequires-Dist: extra @ https://example.test/extra.whl",
     "direct URL dependency"),
    (b"Requires-Dist: base\nRequires-Dist: extra >=2\nDynamic: Requires-Dist", None),
], ids=[
    "duplicate-name", "duplicate-metadata-version", "duplicate-python-requirement",
    "empty-python-requirement", "invalid-utf8-python-requirement", "dynamic-version",
    "direct-dependency", "multiple-dependencies",
])
def test_publish_dry_run_validates_unambiguous_core_metadata(publish_project, capsys, extra, message):
    source, = (publish_project / "dist").glob("*.tar.gz")
    with tarfile.open(source) as archive:
        members = [
            (member, archive.extractfile(member).read() if member.isfile() else None)
            for member in archive
        ]
    with tarfile.open(source, "w:gz") as archive:
        for member, contents in members:
            if member.name.endswith("/PKG-INFO"):
                headers = b"Metadata-Version: 2.4\nName: sample-project\nVersion: 0.1.0\n"
                contents = headers + extra + b"\n\n"
                member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents) if contents is not None else None)

    capsys.readouterr()
    status = main(["publish", str(publish_project), "--dry-run"])
    output = capsys.readouterr()
    if message is None:
        assert status == 0
        assert json.loads(output.out)["artifacts"][-1]["filename"] == source.name
    else:
        assert status == 1
        assert message in output.err


def test_upload_sends_verified_snapshot_and_metadata(
    publish_project, upload_endpoint, monkeypatch, capsys,
):
    url, requests, replies = upload_endpoint
    monkeypatch.setenv("EVOK_PUBLISH_TOKEN", "fixture-token")
    source, = (publish_project / "dist").glob("*.tar.gz")
    verified_source = source.read_bytes()
    replies.extend([(200, lambda: source.write_bytes(b"replaced after preflight")), (201, None)])
    args = ["publish", str(publish_project), "--publish-url", url]
    capsys.readouterr()
    assert main([*args, "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert requests == []
    assert main([*args, "--upload"]) == 0
    output = capsys.readouterr()
    filenames = [entry["filename"] for entry in plan["artifacts"]]
    assert json.loads(output.out) == plan | {"uploaded": filenames}
    assert "fixture-token" not in output.out + output.err
    assert len(requests) == 2
    for (path, authorization, parts), artifact in zip(requests, plan["artifacts"], strict=True):
        assert path == "/legacy/"
        assert base64.b64decode(authorization.removeprefix("Basic ")) == b"__token__:fixture-token"
        fields = {part.get_param("name", header="content-disposition"): part for part in parts}
        binary = fields.pop("content")
        assert binary.get_filename() == artifact["filename"]
        data = binary.get_payload(decode=True)
        assert len(data) == artifact["bytes"]
        assert hashlib.sha256(data).hexdigest() == artifact["sha256"]
        if artifact["kind"] == "sdist":
            assert data == verified_source
        values = {key: part.get_payload() for key, part in fields.items()}
        expected = {
            ":action": "file_upload",
            "protocol_version": "1",
            "sha256_digest": artifact["sha256"],
            "filetype": "bdist_wheel" if artifact["kind"] == "wheel" else "sdist",
            "pyversion": "py3" if artifact["kind"] == "wheel" else "source",
            "name": "sample-project",
            "version": "0.1.0",
        }
        assert {key: values[key] for key in expected} == expected
        assert "metadata_version" in values


def test_upload_requires_token_and_validates_both_files_before_post(
    publish_project, upload_endpoint, monkeypatch, capsys,
):
    url, requests, _ = upload_endpoint
    args = ["publish", str(publish_project), "--publish-url", url, "--upload"]
    monkeypatch.delenv("EVOK_PUBLISH_TOKEN", raising=False)
    assert main(args) == 1
    assert "requires a valid EVOK_PUBLISH_TOKEN" in capsys.readouterr().err
    monkeypatch.setenv("EVOK_PUBLISH_TOKEN", "fixture-token")
    source, = (publish_project / "dist").glob("*.tar.gz")
    source.write_bytes(b"corrupt")
    assert main(args) == 1
    assert "Invalid sdist archive" in capsys.readouterr().err
    assert requests == []


@pytest.mark.parametrize(("status", "message"), [
    (307, "HTTP 307"), (403, "HTTP 403"), (None, "outcome unknown"),
], ids=["redirect", "rejected", "disconnected"])
def test_upload_reports_partial_failure_without_retrying(
    publish_project, upload_endpoint, monkeypatch, capsys, status, message,
):
    url, requests, replies = upload_endpoint
    replies.extend([(200, None), (status, None)])
    monkeypatch.setenv("EVOK_PUBLISH_TOKEN", "fixture-token")
    wheel, = (publish_project / "dist").glob("*.whl")
    capsys.readouterr()
    assert main(["publish", str(publish_project), "--publish-url", url, "--upload"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert message in output.err
    assert f"Confirmed uploads: {wheel.name}" in output.err
    assert "fixture-private-response" not in output.err
    assert "fixture-token" not in output.err
    assert [path for path, _, _ in requests] == ["/legacy/", "/legacy/"]
