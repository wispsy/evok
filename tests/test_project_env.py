import json
import os
import sys
import venv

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


@pytest.mark.skipif(os.name == "nt", reason="Legacy POSIX activation used a directory symlink")
def test_legacy_environment_is_inspectable_and_unmanaged_links_are_rejected(tmp_path):
    store = ProjectEnvironments(tmp_path)
    legacy = store.state / "env-aaaaaaaa"
    (legacy / "bin").mkdir(parents=True)
    (legacy / "bin" / "python").symlink_to(sys.executable)
    (legacy / "pyvenv.cfg").touch()
    store.link.symlink_to(legacy.name, target_is_directory=True)
    assert store.active() == legacy
    assert store.installed()[0].identity is None
    store.link.unlink()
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
