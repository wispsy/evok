import json
import os
import sysconfig
import venv
from pathlib import Path

import pytest

from evok.cli import main
from evok.project_env import ProjectEnvironments, environment_lease


def test_environment_commands_pin_active_previous_and_leased_environments(tmp_path, capsys):
    store = ProjectEnvironments(tmp_path)
    for name in ("env-aaaaaaaa", "env-bbbbbbbb", "env-cccccccc"):
        path = store.state / name
        venv.EnvBuilder(symlinks=os.name != "nt").create(path)
        (path / ".evok-environment.json").write_text(
            json.dumps({"identity": name[-1] * 64, "created": 1})
        )
        store.activate(name)

    project = ["--project", str(tmp_path)]
    assert main(["env", "list", *project]) == 0
    assert "* env-cccccccc" in capsys.readouterr().out
    assert main(["env", "inspect", *project]) == 0
    assert json.loads(capsys.readouterr().out)["identity"] == "c" * 64
    assert main(["env", "rollback", *project]) == 0
    assert store.active().name == "env-bbbbbbbb"
    capsys.readouterr()

    old = store.state / "env-aaaaaaaa"
    gc = ["env", "gc", *project, "--older-than-days", "0"]
    with environment_lease(old), environment_lease(old):
        assert main([*gc, "--apply"]) == 0
        assert old.exists()
    assert main([*gc, "--dry-run"]) == 0
    assert f"Would remove {old}" in capsys.readouterr().out
    assert old.exists()
    assert main([*gc, "--apply"]) == 0
    assert not old.exists()
    assert {env.name for env in store.installed()} == {"env-bbbbbbbb", "env-cccccccc"}


def test_legacy_environment_is_inspectable_and_unmanaged_activation_is_rejected(tmp_path):
    store = ProjectEnvironments(tmp_path)
    legacy = store.state / "env-aaaaaaaa"
    venv.EnvBuilder(symlinks=os.name != "nt").create(legacy)
    store._switch(legacy)
    assert store.active() == legacy
    assert store.installed()[0].identity is None
    store.link.unlink()
    if os.name == "nt":
        store.link.write_text("unmanaged\n", encoding="ascii")
    else:
        store.link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="unmanaged"):
        store.collect(apply=True)


def test_lock_replay_runs_a_script_and_verifies_the_environment(tmp_path, capfd):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "example"\nversion = "1.0"\n')
    script = tmp_path / "where.py"
    script.write_text("import os, sys\nassert os.environ['VIRTUAL_ENV'] == sys.prefix\nprint('ok')\n")

    assert main(["lock", str(tmp_path)]) == 0
    assert main(["sync", str(tmp_path)]) == 0
    assert main(["run", str(script)]) == 0
    assert capfd.readouterr().out.splitlines()[-1] == "ok"
    assert main(["env", "verify", "--project", str(tmp_path)]) == 0
    environment = ProjectEnvironments(tmp_path).active()
    (environment / "pyvenv.cfg").write_text("damaged\n")
    assert main(["env", "verify", "--project", str(tmp_path)]) == 1
    assert main(["sync", str(tmp_path)]) == 0
    assert ProjectEnvironments(tmp_path).active() != environment

def test_packages_reads_selected_environment_metadata_without_startup_hooks(tmp_path, capsys):
    store = ProjectEnvironments(tmp_path)
    first = store.state / "env-aaaaaaaa"
    second = store.state / "env-bbbbbbbb"
    for path in (first, second):
        venv.EnvBuilder(symlinks=os.name != "nt").create(path)
        (path / ".evok-environment.json").write_text(
            json.dumps({"identity": path.name[-1] * 64, "created": 1})
        )
        store.activate(path.name)
    site = store.active()
    paths = {"base": str(site), "platbase": str(site)}
    site = Path(sysconfig.get_path("purelib", "venv", vars=paths))
    for name, version in (("Zed", "1.0"), ("alpha", "2.0")):
        info = site / f"{name}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
    marker = tmp_path / "hook-ran"
    (site / "startup.pth").write_text(f"import pathlib; pathlib.Path({str(marker)!r}).touch()\n")

    command = ["env", "packages", "--project", str(tmp_path)]
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"name": "alpha", "version": "2.0"}, {"name": "Zed", "version": "1.0"}
    ]
    assert not marker.exists()
    assert main([*command, first.name]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main([*command, "unknown"]) == 1
    assert "No matching completed environment" in capsys.readouterr().err
