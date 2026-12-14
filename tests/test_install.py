import os
import subprocess
import sysconfig
from pathlib import Path

import pytest

from evok.cli import main
from evok.project_env import ProjectEnvironments
from evok.venv_paths import python_path, scripts_path


def _library(environment):
    return Path(sysconfig.get_path("purelib", "venv", vars={"base": str(environment)}))


def test_install_project_and_keep_live_environment_on_failure(wheel_index, tmp_path, capsys):
    wheel_index.add("example-pkg", "1.0", ["leaf==1"], sidecar=True)
    wheel_index.add("leaf", "1.0", sidecar=False)
    config = tmp_path / "pyproject.toml"
    content = '[project]\nname = "consumer"\nversion = "1.0"\ndependencies = ["example-pkg"]\n'
    config.write_text(content)
    args = ["install", str(tmp_path), "--index-url", wheel_index.url]
    state = tmp_path / ".evok"
    assert main([*args, "--dry-run"]) == 0
    assert "example_pkg-1.0-py3-none-any.whl sha256:" in capsys.readouterr().out
    assert not state.exists()

    assert main(args) == 0
    store = ProjectEnvironments(tmp_path)
    active = store.active()
    lock = tmp_path / "evok.lock"
    locked_selection = lock.read_bytes()
    command = "example-pkg.exe" if os.name == "nt" else "example-pkg"
    result = subprocess.run([scripts_path(active) / command], check=True, capture_output=True, text=True)
    assert result.stdout.strip() == "installed from a wheel"
    subprocess.run(
        [python_path(active), "-I", "-c", "import example_pkg, leaf"], check=True
    )
    assert config.read_text() == content

    wheel_index.requests.clear()
    assert main(args) == 0
    assert all(
        request.endswith(("/", ".metadata")) or "leaf-" in request
        for request in wheel_index.requests
    )
    assert store.active() == active
    url = wheel_index.add("example-pkg", "2.0", ["leaf==1"], sidecar=True)
    wheel_index.responses[url] += b"changed"
    assert main(args) == 1
    assert "SHA256 mismatch" in capsys.readouterr().err
    assert store.active() == active
    assert lock.read_bytes() == locked_selection
    assert [path for path in state.glob("env-*") if path.is_dir()] == [active]


def test_install_removes_an_environment_when_installation_fails(wheel_index, tmp_path, monkeypatch):
    import venv

    from evok.install import execute_install, plan_install

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "consumer"\nversion = "1"\n')
    plan = plan_install(tmp_path, index_url=wheel_index.url)
    active = execute_install(plan).resolve(strict=True)
    wheel_index.add("example-pkg", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example-pkg"]\n'
    )
    plan = plan_install(tmp_path, index_url=wheel_index.url)

    def fail(_builder, _directory):
        raise OSError("environment setup failed")

    monkeypatch.setattr(venv.EnvBuilder, "create", fail)
    with pytest.raises(OSError, match="environment setup failed"):
        execute_install(plan)
    assert ProjectEnvironments(tmp_path).active() == active
    assert [path for path in plan.environment.parent.glob("env-*") if path.is_dir()] == [active]


@pytest.mark.parametrize("damage", ["missing", "modified", "record"])
def test_sync_repairs_damaged_environment(wheel_index, tmp_path, damage):
    wheel_index.add("example-pkg", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example-pkg"]\n'
    )
    assert main(["install", str(tmp_path), "--index-url", wheel_index.url]) == 0
    store = ProjectEnvironments(tmp_path)
    old = store.active()
    if damage == "record":
        next(_library(old).glob("*.dist-info/RECORD")).unlink()
    else:
        source = _library(old) / "example_pkg/__init__.py"
        if damage == "missing":
            source.unlink()
        else:
            source.write_bytes(b"x" * source.stat().st_size)

    wheel_index.requests.clear()
    assert main(["sync", str(tmp_path)]) == 0
    assert store.active() != old
    assert store.previous(store.active()) is None
    assert not wheel_index.requests
    with pytest.raises(ValueError, match="damaged files"):
        store.activate(old.name)


@pytest.mark.parametrize("damage_replacement", [False, True])
def test_sync_recovers_an_interrupted_lock_and_activation(
    wheel_index, tmp_path, capsys, monkeypatch, damage_replacement
):
    wheel_index.add("example-pkg", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example-pkg"]\n'
    )
    args = ["install", str(tmp_path), "--index-url", wheel_index.url]
    assert main(args) == 0
    store = ProjectEnvironments(tmp_path)
    old = store.active()
    lock = tmp_path / "evok.lock"
    previous_lock = lock.read_bytes()
    wheel_index.add("example-pkg", "2.0")

    def interrupt(self, path):
        raise OSError("interrupted before activation")

    with monkeypatch.context() as patch:
        patch.setattr(ProjectEnvironments, "_activate", interrupt)
        assert main(args) == 1
    assert "interrupted before activation" in capsys.readouterr().err
    assert store.active() == old
    assert lock.read_bytes() != previous_lock
    assert main(["sync", str(tmp_path), "--dry-run"]) == 1
    assert "Interrupted installation" in capsys.readouterr().err

    replacement = next(env.path for env in store.installed() if env.path != old)
    if damage_replacement:
        next(_library(replacement).glob("*.dist-info/RECORD")).unlink()
    assert main(["sync", str(tmp_path)]) == 0
    assert store.active() == (old if damage_replacement else replacement)
    assert (lock.read_bytes() == previous_lock) is damage_replacement
    assert not (store.state / ".evok-install-transaction.json").exists()


@pytest.mark.parametrize("drift", ["added file", "mode", "interpreter"])
def test_verify_rejects_unrecorded_environment_changes(wheel_index, tmp_path, capsys, drift):
    wheel_index.add("example-pkg", "1.0")
    config = tmp_path / "pyproject.toml"
    config.write_text('[project]\nname="consumer"\ndependencies=["example-pkg"]\n')
    assert main(["install", str(tmp_path), "--index-url", wheel_index.url]) == 0
    store = ProjectEnvironments(tmp_path)
    old = store.active()
    scripts = scripts_path(old)
    subprocess.run([python_path(old), "-I", "-c", "import example_pkg"], check=True)
    assert list(_library(old).glob("example_pkg/__pycache__/*.pyc"))
    verify = ["env", "verify", "--project", str(tmp_path)]
    assert main(verify) == 0
    if drift == "added file":
        changed = _library(old) / "additional.pth"
        changed.write_text("# Unrecorded path file\n")
    elif drift == "mode":
        changed = scripts / ("example-pkg.exe" if os.name == "nt" else "example-pkg")
        changed.chmod(0o444 if os.name == "nt" else 0o644)
    elif os.name == "nt":
        changed = python_path(old)
        changed.write_bytes(b"changed interpreter")
    else:
        changed = scripts / "python3"
        changed.unlink()
        changed.symlink_to("missing-interpreter")
    capsys.readouterr()
    assert main(verify) == 1
    assert "damaged files" in capsys.readouterr().err
    assert store.active() == old

    wheel_index.requests.clear()
    assert main(["sync", str(tmp_path)]) == 0
    assert store.active() != old
    assert changed.exists() or changed.is_symlink()
    assert not wheel_index.requests
    assert main(verify) == 0

    config.write_text('[project]\nname="consumer"\ndependencies=[]\n')
    assert main(verify) == 1
    assert "stale" in capsys.readouterr().err
    if drift == "mode" and os.name == "nt":
        changed.chmod(0o755)


def test_sync_upgrades_layout_receipts_without_deleting_the_previous_environment(tmp_path):
    import json

    (tmp_path / "pyproject.toml").write_text('[project]\nname="consumer"\n')
    assert main(["install", str(tmp_path)]) == 0
    store = ProjectEnvironments(tmp_path)
    old = store.active()
    receipt = old / ".evok-environment.json"
    data = json.loads(receipt.read_text())
    del data["integrity"]["layout"]
    receipt.write_text(json.dumps(data))

    verify = ["env", "verify", "--project", str(tmp_path)]
    assert main(verify) == 1
    assert main(["sync", str(tmp_path)]) == 0
    assert store.previous(store.active()) == old
    assert main(verify) == 0
