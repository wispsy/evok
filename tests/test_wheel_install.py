import csv
import io
import json
import os
import subprocess
import venv
import zipfile
from pathlib import Path

import pytest
from evok_build import Builder

from evok.venv_paths import python_path, scripts_path
from evok.wheel_install import execute_wheel_install, plan_wheel_install


def make_wheel(root, name):
    project = root / name
    source = project / "src" / name
    source.mkdir(parents=True)
    (source / "__init__.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "def main():\n"
        "    if len(sys.argv) > 1:\n"
        "        Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]), encoding='utf-8')\n"
        "        return 42\n"
        "    print('entry works')\n"
    )
    (project / "pyproject.toml").write_text(
        f"""[project]
name = "{name}"
version = "1"
[project.scripts]
shared-console = "{name}:main"
[project.gui-scripts]
shared-gui = "{name}:main"
[tool.evok-build]
data = {{scripts = "scripts", data = "assets", headers = "headers"}}
"""
    )
    for filename, text in {
        "scripts/raw-command": "#!python\nprint('script works')\n",
        "assets/share/demo.txt": "wheel data\n",
        "headers/demo.h": "header\n",
    }.items():
        file = project / filename
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    builder = Builder(project)
    artifact = builder.execute(builder.plan("wheel"), root / "wheels")
    return artifact.path.name, artifact.path.read_bytes()


def test_wheel_spread_launchers_and_installed_record(tmp_path):
    filename, data = make_wheel(tmp_path, "example")
    environment = tmp_path / "env with spaces"
    venv.EnvBuilder(symlinks=os.name != "nt").create(environment)
    plan = plan_wheel_install(environment, filename, data)
    assert not (environment / "share" / "demo.txt").exists()
    execute_wheel_install(plan, data)
    scripts = scripts_path(environment)
    extension = ".exe" if os.name == "nt" else ""
    for name, expected in [("shared-console", "entry works"), ("raw-command", "script works")]:
        result = subprocess.run(
            [str(scripts / (name + extension))], check=True, capture_output=True, text=True,
            timeout=15,
        )
        assert result.stdout.strip() == expected
    args = ["two words", 'quoted"value', "日本語", "trailing\\", ""]
    for command in ("shared-console", "shared-gui"):
        output = tmp_path / f"{command} args.json"
        result = subprocess.run([scripts / (command + extension), output, *args], check=False, timeout=15)
        assert result.returncode == 42
        assert json.loads(output.read_text(encoding="utf-8")) == args
    assert (environment / "share" / "demo.txt").read_text() == "wheel data\n"
    assert next((environment / "include" / "site").glob("python*/example/demo.h")).is_file()
    subprocess.run(
        [
            str(python_path(environment)),
            "-I",
            "-c",
            (
                "from importlib.metadata import distribution;"
                "from importlib.util import find_spec;"
                "assert distribution('example').read_text('INSTALLER') == 'evok\\n';"
                "assert find_spec('pip') is None"
            ),
        ],
        check=True,
    )
    with (environment / plan.record).open(newline="") as stream:
        rows = {name: (digest, size) for name, digest, size in csv.reader(stream)}
    script_rows = [name for name in rows if name.endswith(f"/{scripts.name}/raw-command{extension}")]
    assert len(script_rows) == 1 and rows[script_rows[0]][0].startswith("sha256=")
    assert rows[plan.record.relative_to(plan.library).as_posix()] == ("", "")

    other_name, other_data = make_wheel(tmp_path, "another")
    other = plan_wheel_install(environment, other_name, other_data)
    with pytest.raises(ValueError, match="overwrite"):
        execute_wheel_install(other, other_data)
    assert not (environment / other.record).exists()


def replace_archive_member(data, member, replacement):
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as archive, zipfile.ZipFile(result, "w") as output:
        for name in archive.namelist():
            output.writestr(name, replacement if name == member else archive.read(name))
        if member not in archive.namelist():
            output.writestr(member, replacement)
    return result.getvalue()


def test_wheel_validation_checks_record_and_paths_before_writing(tmp_path):
    filename, data = make_wheel(tmp_path, "example")
    target = tmp_path / "new-env"
    bad_record = replace_archive_member(data, "example/__init__.py", b"c" * 36)
    with pytest.raises(ValueError, match="RECORD (hash|hash or size)"):
        plan_wheel_install(target, filename, bad_record)
    bad_path = replace_archive_member(data, "../outside", b"unexpected")
    with pytest.raises(ValueError, match="Invalid wheel path"):
        plan_wheel_install(target, filename, bad_path)
    plan = plan_wheel_install(target, filename, data)
    with pytest.raises(ValueError, match="changed after planning"):
        execute_wheel_install(plan, bad_record)
    assert not target.exists()
    assert not (Path(tmp_path) / "outside").exists()
