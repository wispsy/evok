import hashlib
import io
import json
import shutil
import tarfile

import pytest

from evok.cli import main


@pytest.fixture
def publish_project(tmp_path):
    assert main(["init", str(tmp_path), "--name", "sample-project"]) == 0
    assert main(["build", str(tmp_path)]) == 0
    return tmp_path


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
