import json
import platform
import subprocess

import pytest

from evok.cli import main
from evok.venv_paths import python_path


@pytest.mark.parametrize("compact", [False, True])
def test_venv_creates_environment_with_exact_python(tmp_path, monkeypatch, compact):
    monkeypatch.chdir(tmp_path)
    version = platform.python_version()
    (tmp_path / ".python-version").write_text("3.11.9999\n", encoding="utf-8")
    if compact:
        args = ["venv", f"--python{version}"]
        destination = tmp_path / ".venv"
    else:
        args = ["venv", "--python", version, "my environment"]
        destination = tmp_path / "my environment"

    assert main(args) == 0
    result = subprocess.check_output([
        str(python_path(destination)), "-I", "-c",
        ("import json, platform, sys; print(json.dumps([platform.python_version(), "
         "sys.prefix != sys.base_prefix]))"),
    ], text=True)
    assert json.loads(result) == [version, True]
    assert main(args) == 1
    assert (destination / "pyvenv.cfg").is_file()
    assert not (tmp_path / ".evok").exists()
    assert not (tmp_path / "evok.lock").exists()


def test_venv_refuses_missing_patch_before_creating_destination(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVOK_PYTHON_DIR", str(tmp_path / "managed"))
    monkeypatch.setattr("evok.interpreters._path_candidates", lambda: ())
    assert main(["venv", "--python3.11.9999"]) == 1
    assert "No installed CPython matching 3.11.9999" in capsys.readouterr().err
    assert not (tmp_path / ".venv").exists()


def test_venv_cleans_up_after_creation_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def interrupted_builder(_builder, destination):
        (destination / "pyvenv.cfg").write_text("partial", encoding="utf-8")
        raise OSError("creation failed")

    monkeypatch.setattr("venv.EnvBuilder.create", interrupted_builder)
    assert main(["venv"]) == 1
    assert "creation failed" in capsys.readouterr().err
    assert not (tmp_path / ".venv").exists()
