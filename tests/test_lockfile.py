import json
from dataclasses import replace

import pytest

from evok.cli import main
from evok.lockfile import LOCK_NAME, Lockfile, plan_lock, plan_sync
from evok.markers import marker_environment
from evok.targets import ResolutionTarget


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
    lock = json.loads(planned)
    assert lock["project"]["dependencies"] == ["example-pkg"]
    assert plan_sync(tmp_path).wheels[0].url == url

    lock["version"] = 1
    lock["target"] = marker_environment()
    lock["project"].pop("groups")
    lock["project"]["dependencies"] *= 2
    path.write_text(json.dumps(lock))
    wheel_index.requests.clear()
    wheel_index.files.clear()
    assert main(["sync", str(tmp_path), "--dry-run"]) == 0
    assert not wheel_index.requests
    assert main(["sync", str(tmp_path)]) == 0
    assert wheel_index.requests == [url]
    assert json.loads(path.read_text())["project"]["dependencies"] == ["example-pkg"] * 2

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
    wrong["target"]["target"]["architecture"] = "another"
    path.write_text(json.dumps(wrong))
    assert main(["sync", str(tmp_path)]) == 1
    assert "different interpreter or platform" in capsys.readouterr().err
    wrong = json.loads(original)
    wrong["wheels"][0]["filename"] = "../wheel.whl"
    path.write_text(json.dumps(wrong))
    assert main(["sync", str(tmp_path)]) == 1
    assert "Invalid wheel filename" in capsys.readouterr().err
    assert not (tmp_path / ".evok").exists()


def test_dependency_groups_are_selected_and_replayed(wheel_index, tmp_path, capsys):
    wheel_index.add("example-pkg", "1.0")
    wheel_index.add("another-pkg", "1.0")
    config = tmp_path / "pyproject.toml"
    text = """[project]
name = "consumer"
[dependency-groups]
lint = ["example-pkg"]
Dev_Tools = [{include-group = "lint"}, "another-pkg"]
cycle = [{include-group = "cycle"}]
"""
    config.write_text(text)
    args = ["lock", str(tmp_path), "--index-url", wheel_index.url]
    assert main(args) == 0
    path = tmp_path / LOCK_NAME
    assert json.loads(path.read_text())["version"] == 3
    assert main([*args, "--group", "DEV-tools"]) == 0
    lock = Lockfile.from_json(path.read_text())
    assert lock.groups == ("dev-tools",)
    assert len(plan_sync(tmp_path).wheels) == 2

    assert main([*args, "--group", "cycle"]) == 1
    assert "Dependency group cycle" in capsys.readouterr().err
    assert main([*args, "--group", "unknown"]) == 1
    assert "Unknown dependency group" in capsys.readouterr().err
    config.write_text(text.replace('"example-pkg"', '"example-pkg>=2"'))
    assert main(["sync", str(tmp_path), "--dry-run"]) == 1
    assert "stale" in capsys.readouterr().err


def test_foreign_target_locks_linux_wheel_and_marker_dependencies(wheel_index, tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\nrequires-python=">=3.12"\n'
        "dependencies=['example; sys_platform == \"linux\"', "
        "'unavailable; sys_platform == \"win32\"']\n"
    )
    pure = wheel_index.add("example", "1.0", ['leaf; python_version == "3.14"'])
    native = "example-1.0-cp314-cp314-manylinux_2_17_aarch64.whl"
    wheel_index.offer(
        "example", native, wheel_index.responses[pure], **{"requires-python": ">=3.14"}
    )
    wheel_index.add("leaf", "1.0")

    assert (
        main(
            [
                "lock",
                str(tmp_path),
                "--index-url",
                wheel_index.url,
                "--python",
                "3.14",
                "--platform",
                "linux",
                "--arch",
                "aarch64",
                "--platform-version",
                "2.17",
            ]
        )
        == 0
    )
    lock = Lockfile.from_json((tmp_path / LOCK_NAME).read_text())
    assert [wheel.filename for wheel in lock.wheels] == [native, "leaf-1.0-py3-none-any.whl"]
    assert all("unavailable" not in request for request in wheel_index.requests)


@pytest.mark.parametrize("new_version,compatible", [("99.1", True), ("1.0", False)])
def test_portable_lock_replay_rechecks_marker_outcomes(
    wheel_index, tmp_path, monkeypatch, new_version, compatible
):
    target = replace(ResolutionTarget.current(), platform_release="99.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=[\'example; platform_release >= "90.0"\']\n'
    )
    wheel_index.add("example", "1.0")
    lock = plan_lock(tmp_path, index_url=wheel_index.url, target=target)
    actual = marker_environment() | {"platform_release": new_version}
    monkeypatch.setattr("evok.targets.marker_environment", lambda: actual)
    if compatible:
        assert lock.install_plan(tmp_path).wheels == lock.wheels
    else:
        with pytest.raises(ValueError, match="marker or Requires-Python outcome changed"):
            lock.install_plan(tmp_path)


def test_direct_wheel_provenance_is_locked_and_installed(wheel_index, tmp_path):
    url = wheel_index.add("example-pkg", "1.0")
    digest = wheel_index.digest(wheel_index.responses[url])
    wheel_index.files.clear()
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname="consumer"\ndependencies=["example-pkg @ {url}#sha256={digest}"]\n'
    )
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 0
    lock = Lockfile.from_json((tmp_path / LOCK_NAME).read_text())
    assert lock.wheels[0].direct and lock.wheels[0].sha256 == digest
    assert main(["sync", str(tmp_path)]) == 0
    origin = next(
        (tmp_path / ".evok" / "venv").glob("lib/python*/site-packages/*.dist-info/direct_url.json")
    )
    assert json.loads(origin.read_text()) == {
        "url": url,
        "archive_info": {"hashes": {"sha256": digest}},
    }
    assert not any("/simple/" in request for request in wheel_index.requests)


@pytest.mark.parametrize("absolute", [False, True])
def test_locked_local_wheel_relocation_and_remapping(wheel_index, tmp_path, absolute):
    url = wheel_index.add("example-pkg", "1.0")
    wheel_index.add("example-pkg", "9.0")
    content = wheel_index.responses[url]
    digest = wheel_index.digest(content)
    root = tmp_path / "project"
    wheel_directory = tmp_path / "external" if absolute else root / "wheels"
    wheel_directory.mkdir(parents=True)
    root.mkdir(exist_ok=True)
    wheel = wheel_directory / url.split("/")[-1]
    wheel.write_bytes(content)
    logical_path = wheel if absolute else wheel.relative_to(root)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["example-pkg>=1"]\n'
        '[tool.evok.sources]\n'
        f'example-pkg = {{path = {json.dumps(logical_path.as_posix())}, sha256 = "{digest}"}}\n'
    )
    command = ["lock", str(root), "--index-url", wheel_index.url]
    assert main(command) == 0
    contents = (root / LOCK_NAME).read_text()
    entry, = json.loads(contents)["wheels"]
    assert entry["path"] == logical_path.as_posix()
    assert "url" not in entry
    moved_root = root.rename(tmp_path / "moved-project")
    if absolute:
        moved_wheel = wheel_directory.rename(tmp_path / "moved-external") / wheel.name
        assert main(["sync", str(moved_root)]) == 1
        state = moved_root / ".evok"
        state.mkdir(exist_ok=True)
        (state / "source-map.toml").write_text(
            f'example-pkg = {json.dumps(moved_wheel.as_posix())}\n'
        )
    else:
        moved_wheel = moved_root / logical_path
    assert main(["sync", str(moved_root)]) == 0
    assert (moved_root / LOCK_NAME).read_text() == contents
    installed = next(
        (moved_root / ".evok/venv").glob("lib/python*/site-packages/*.dist-info/direct_url.json")
    )
    assert json.loads(installed.read_text())["url"] == moved_wheel.resolve().as_uri()
    assert not wheel_index.requests
    previous = (moved_root / ".evok/venv").resolve()
    moved_wheel.write_bytes(b"substituted artifact")
    assert main(["sync", str(moved_root)]) == 1
    assert (moved_root / ".evok/venv").resolve() == previous
    assert (moved_root / LOCK_NAME).read_text() == contents
    if not absolute:
        moved_wheel.unlink()
        other = tmp_path / wheel.name
        other.write_bytes(content)
        moved_wheel.symlink_to(other)
        assert main(["sync", str(moved_root)]) == 1
    assert not wheel_index.requests


def test_install_from_locked_wheels_replays_artifact_without_index_queries(wheel_index, tmp_path):
    url = wheel_index.add("example", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example"]\n'
    )
    snapshot = tmp_path / "ci.lock"
    snapshot.write_text(plan_lock(tmp_path, index_url=wheel_index.url).to_json())
    wheel_index.add("example", "2.0")
    wheel_index.requests.clear()
    assert main(["install", str(tmp_path), "--locked-wheels", str(snapshot)]) == 0
    assert plan_sync(tmp_path).wheels[0].url == url
    assert wheel_index.requests == [url]
