import json

from evok.cli import main
from evok.lockfile import LOCK_NAME, Lockfile, plan_sync


def test_lock_is_deterministic_and_sync_consumes_only_artifacts(wheel_index, tmp_path, capsys):
    url = wheel_index.add("example-pkg", "1.0")
    config = tmp_path / "pyproject.toml"
    text = '[project]\nname = "consumer"\ndependencies = ["example-pkg"]\n'
    config.write_text(text)
    args = ["lock", str(tmp_path), "--index-url", wheel_index.url]
    path = tmp_path / LOCK_NAME
    assert main([*args, "--dry-run"]) == 0
    planned = capsys.readouterr().out
    assert not path.exists()
    assert main(args) == 0
    assert path.read_text() == planned
    assert Lockfile.from_json(planned).to_json() == planned
    assert plan_sync(tmp_path).wheels[0].url == url

    wheel_index.requests.clear()
    wheel_index.files.clear()
    assert main(["sync", str(tmp_path), "--dry-run"]) == 0
    assert not wheel_index.requests
    assert main(["sync", str(tmp_path)]) == 0
    assert wheel_index.requests == [url]

    config.write_text(text.replace("example-pkg", "another"))
    assert main(["sync", str(tmp_path)]) == 1
    assert "stale" in capsys.readouterr().err


def test_sync_rejects_wrong_target_and_malformed_artifact(wheel_index, tmp_path, capsys):
    wheel_index.add("example-pkg", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example-pkg"]\n'
    )
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 0
    path = tmp_path / LOCK_NAME
    original = path.read_text()
    wrong = json.loads(original)
    wrong["target"]["sys_platform"] = "another"
    path.write_text(json.dumps(wrong))
    assert main(["sync", str(tmp_path)]) == 1
    assert "different interpreter or platform" in capsys.readouterr().err
    wrong = json.loads(original)
    wrong["wheels"][0]["filename"] = "../wheel.whl"
    path.write_text(json.dumps(wrong))
    assert main(["sync", str(tmp_path)]) == 1
    assert "Invalid wheel filename" in capsys.readouterr().err
    assert not (tmp_path / ".evok").exists()
