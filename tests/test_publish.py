import hashlib
import json
import shutil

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
