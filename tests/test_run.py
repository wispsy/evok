import json
import shutil
import sys

import pytest

from evok.cli import main
from evok.project_env import ProjectEnvironments


def test_project_run_uses_installed_environment_and_propagates_exit(wheel_index, tmp_path, capfd):
    wheel_index.add("example-pkg", "1.0")
    config = tmp_path / "pyproject.toml"
    text = '[project]\nname="consumer"\ndependencies=["example-pkg"]\n'
    config.write_text(text)
    folder = tmp_path / "examples"
    folder.mkdir()
    # A tool-only pyproject does not shadow the parent project.
    (folder / "pyproject.toml").write_text("[tool.example]\n")
    script = folder / "main.py"
    script.write_text(
        "import example_pkg, os, sys\n"
        "from pathlib import Path\n"
        "assert Path(sys.prefix) == Path(os.environ['VIRTUAL_ENV'])\n"
        "example_pkg.main()\n"
        "print(sys.argv[1:])\n"
        "raise SystemExit(7)\n"
    )
    assert main(["run", str(script)]) == 1
    assert "evok.lock is missing" in capfd.readouterr().err
    assert main(["install", str(tmp_path), "--index-url", wheel_index.url]) == 0
    assert (tmp_path / "evok.lock").is_file()
    store = ProjectEnvironments(tmp_path)
    active = store.active()
    capfd.readouterr()

    wheel_index.requests.clear()
    wheel_index.responses.clear()
    wheel_index.files.clear()
    assert main(["run", str(script), "--", "--flag", "value"]) == 7
    captured = capfd.readouterr()
    assert captured.out.splitlines() == ["installed from a wheel", "['--flag', 'value']"]
    assert not wheel_index.requests
    assert store.active() == active

    config.write_text(text.replace('["example-pkg"]', "[]"))
    assert main(["run", str(script)]) == 1
    assert "stale" in capfd.readouterr().err


def test_project_run_provisions_from_lock_if_environment_is_missing(wheel_index, tmp_path, capfd):
    wheel = wheel_index.add("example-pkg", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example-pkg"]\n'
    )
    script = tmp_path / "main.py"
    script.write_text("from example_pkg import main\nmain()\n")
    assert main(["lock", str(tmp_path), "--index-url", wheel_index.url]) == 0
    capfd.readouterr()
    assert ProjectEnvironments(tmp_path).active() is None

    wheel_index.requests.clear()
    assert main(["run", str(script)]) == 0
    assert capfd.readouterr().out.splitlines() == ["installed from a wheel"]
    assert wheel_index.requests == [wheel]


def test_standalone_script_keeps_in_process_arguments(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("EVOK_CACHE_DIR", str(tmp_path / "cache"))
    script = tmp_path / "main.py"
    script.write_text("import sys\nprint(sys.argv[1:])\n")
    original = sys.argv
    assert main(["run", str(script), "--flag"]) == 0
    assert capsys.readouterr().out == "['--flag']\n"
    assert sys.argv is original


def test_inline_script_runs_from_an_isolated_reusable_lock(wheel_index, tmp_path, capfd):
    wheel_index.add("example-pkg", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "parent"\ndependencies = ["missing-parent-dependency"]\n',
        encoding="utf-8",
    )
    script = tmp_path / "standalone.py"
    source = (
        "# coding: latin-1\n"
        "# /// script\n"
        '# dependencies = ["example-pkg==1.0"]\n'
        '# requires-python = ">=3.11"\n'
        "#\n"
        "# [tool.example]\n"
        '# encoding = "café"\n'
        "# ///\n"
        "import sys\n"
        "from example_pkg import main\n"
        "main()\n"
        "print(sys.argv[1:])\n"
        "print(sys.prefix)\n"
        "raise SystemExit(7)\n"
    )
    script.write_text(source, encoding="latin-1")
    command = ["run", "--index-url", wheel_index.url, str(script), "--flag"]
    assert main(command) == 7
    installed = capfd.readouterr().out.splitlines()
    assert installed[:2] == ["installed from a wheel", "['--flag']"]
    assert wheel_index.requests
    assert not (tmp_path / "evok.lock").exists()
    assert not (tmp_path / ".evok").exists()

    wheel_index.requests.clear()
    wheel_index.responses.clear()
    wheel_index.files.clear()
    script.write_text(source.replace("print(sys.prefix)", "print(sys.prefix)  # edited"), encoding="latin-1")
    assert main(command) == 7
    assert capfd.readouterr().out.splitlines() == installed
    assert not wheel_index.requests

    script.write_text(source.replace("example-pkg==1.0", "example-pkg==2.0"), encoding="latin-1")
    assert main(command) == 1
    assert "example-pkg" in capfd.readouterr().err


def test_inline_script_rejects_duplicate_metadata_and_incompatible_python(tmp_path, capsys):
    script = tmp_path / "inline.py"
    block = "# /// script\n# dependencies = []\n# ///\n"
    script.write_text(block + "\n" + block, encoding="utf-8")
    assert main(["run", str(script)]) == 1
    assert "Multiple inline 'script' blocks" in capsys.readouterr().err
    script.write_text('# /// script\n# requires-python = ">=99"\n# ///\n', encoding="utf-8")
    assert main(["run", str(script)]) == 1
    assert "No installed CPython satisfying >=99" in capsys.readouterr().err


def test_script_lock_replays_after_relocation(wheel_index, tmp_path, capfd, monkeypatch):
    wheel_index.add("example-pkg", "1.0")
    script = tmp_path / "tool.py"
    script.write_text(
        '# /// script\n# dependencies = ["example-pkg==1.0"]\n# ///\n'
        "from example_pkg import main\nmain()\n",
        encoding="utf-8",
    )
    adjacent = tmp_path / "tool.py.lock"
    command = ["lock", "--script", str(script), "--index-url", wheel_index.url]
    assert main([*command, "--dry-run"]) == 0
    preview = json.loads(capfd.readouterr().out)
    assert not adjacent.exists()
    assert main(command) == 0
    capfd.readouterr()
    assert json.loads(adjacent.read_text(encoding="utf-8")) == preview
    assert preview["index"] == wheel_index.url
    assert preview["wheels"][0]["sha256"]
    assert main(["run", str(script)]) == 0
    assert capfd.readouterr().out.splitlines() == ["installed from a wheel"]

    moved = tmp_path / "moved"
    moved.mkdir()
    (moved / "pyproject.toml").write_text(
        '[project]\nname = "parent"\ndependencies = ["missing-parent-dependency"]\n',
        encoding="utf-8",
    )
    script = script.rename(moved / script.name)
    adjacent = adjacent.rename(moved / adjacent.name)
    cold = tmp_path / "cold"
    shutil.copytree(tmp_path / "artifact-cache" / "artifacts", cold / "artifacts")
    monkeypatch.setenv("EVOK_CACHE_DIR", str(cold))
    wheel_index.requests.clear()
    wheel_index.responses.clear()
    wheel_index.files.clear()

    assert main(["run", str(script)]) == 0
    assert capfd.readouterr().out.splitlines() == ["installed from a wheel"]
    assert not wheel_index.requests
    assert not (moved / "evok.lock").exists()
    assert not (moved / ".evok").exists()
    assert json.loads(adjacent.read_text(encoding="utf-8")) == preview
    assert main(["run", "--index-url", "https://different.example/simple/", str(script)]) == 1
    assert "differs from the script lock" in capfd.readouterr().err
    assert not wheel_index.requests


def test_script_lock_rejects_stale_metadata_and_target(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("EVOK_CACHE_DIR", str(tmp_path / "cache"))
    script = tmp_path / "tool.py"
    source = '# /// script\n# dependencies = []\n# ///\nprint("executed")\n'
    script.write_text(source, encoding="utf-8")
    assert main(["lock", "--script", str(script)]) == 0
    capsys.readouterr()
    adjacent = tmp_path / "tool.py.lock"
    original = adjacent.read_bytes()
    script.write_text(source.replace("[]", '["changed"]'), encoding="utf-8")
    assert main(["run", str(script)]) == 1
    assert "Script lock is stale" in capsys.readouterr().err

    script.write_text(source, encoding="utf-8")
    lock = json.loads(original)
    lock["target"]["target"]["python"] = "3.10.0"
    adjacent.write_text(json.dumps(lock), encoding="utf-8")
    assert main(["run", str(script)]) == 1
    assert "different interpreter or platform" in capsys.readouterr().err
    assert not (tmp_path / "cache" / "scripts").exists()

    script.write_text('print("executed")\n', encoding="utf-8")
    assert main(["run", str(script)]) == 1
    assert "Script lock requires inline metadata" in capsys.readouterr().err


def test_script_edit_preserves_source_and_changes_adjacent_lock(wheel_index, tmp_path, capfd):
    wheel_index.add("example-pkg", "1.0")
    script = tmp_path / "standalone.py"
    source = (
        "# coding: latin-1\r\n"
        "# /// script\r\n"
        '# requires-python = ">=3.11"\r\n'
        "# dependencies = [\r\n"
        "#     # keep my comment\r\n"
        "# ]\r\n"
        "#\r\n"
        "# [tool.example]\r\n"
        '# encoding = "café"\r\n'
        "# ///\r\n"
        "from example_pkg import main\r\n"
        "main()"
    ).encode("latin-1")
    script.write_bytes(source)
    lock = ["lock", "--script", str(script), "--index-url", wheel_index.url]
    assert main(lock) == 0
    lock_path = script.with_name(script.name + ".lock")
    original_lock = lock_path.read_bytes()
    capfd.readouterr()

    requirement = "example-pkg; python_version >= '3.11'"
    add = ["add", "--script", str(script), requirement]
    assert main([*add, "--dry-run"]) == 0
    assert requirement in capfd.readouterr().out
    assert script.read_bytes() == source
    assert main(add) == 0
    edited = script.read_bytes()
    assert edited == source.replace(
        b"# ]\r\n", f'#     "{requirement}",\r\n# ]\r\n'.encode(),
    )
    assert main(add) == 0
    assert "No dependency changes." in capfd.readouterr().out
    assert script.read_bytes() == edited
    assert lock_path.read_bytes() == original_lock
    assert main(["run", str(script)]) == 1
    assert "Script lock is stale" in capfd.readouterr().err
    assert main(lock) == 0
    capfd.readouterr()
    assert main(["run", str(script)]) == 0
    assert capfd.readouterr().out.strip() == "installed from a wheel"
    assert main(["remove", "--script", str(script), "Example_pkg"]) == 0
    assert b"keep my comment" in script.read_bytes()
    assert requirement.encode() not in script.read_bytes()
    assert main(["run", str(script)]) == 1
    assert "Script lock is stale" in capfd.readouterr().err


def test_script_edit_inserts_missing_dependencies_in_utf8_bom_script(tmp_path):
    script = tmp_path / "script.py"
    raw = '# /// script\n# [tool.example]\n# title = "café"\n# ///\nprint(1)\n'
    script.write_bytes(raw.encode("utf-8-sig"))
    assert main(["add", "example-pkg", "--script", str(script)]) == 0
    expected = raw.replace("# [tool", '# dependencies = ["example-pkg"]\n# [tool')
    assert script.read_bytes() == expected.encode("utf-8-sig")


@pytest.mark.parametrize("raw", [
    "# /// script\n# dependencies = []\nprint(1)\n",
    "# /// script\n# dependencies = [\n# ///\n",
    "# /// script\n# ///\n# /// script\n# ///\n",
    "# /// script\n# ///\n# /// script\n# dependencies = []\n",
])
def test_script_edit_refuses_invalid_metadata_without_writing(raw, tmp_path):
    script = tmp_path / "script.py"
    script.write_bytes(raw.encode())
    assert main(["add", "--script", str(script), "example-pkg"]) == 1
    assert script.read_bytes() == raw.encode()


def test_explicit_installed_python_overrides_pin_and_replays_lock(tmp_path, capfd):
    import platform

    script = tmp_path / "tool.py"
    script.write_text(
        '# /// script\n# requires-python = ">=3.11"\n# ///\n'
        "import platform, sys\nprint(platform.python_version(), sys.argv[1:])\n",
        encoding="utf-8",
    )
    pin = tmp_path / ".python-version"
    pin.write_text("not-a-version\n", encoding="utf-8")
    assert main(["lock", "--script", str(script)]) == 1
    assert "must contain one CPython version" in capfd.readouterr().err
    assert not script.with_suffix(".py.lock").exists()
    request = ["--with-python", sys.executable]
    assert main([*request, "lock", "--script", str(script)]) == 0
    capfd.readouterr()
    recorded = json.loads(script.with_suffix(".py.lock").read_bytes())
    assert recorded["target"]["target"]["python"] == platform.python_version()
    assert main([*request, "run", str(script), "--with-python", "user-arg"]) == 0
    assert capfd.readouterr().out.strip() == f"{platform.python_version()} ['--with-python', 'user-arg']"
    pin.write_text(platform.python_version() + "\n", encoding="utf-8")
    assert main(["run", str(script)]) == 0


def test_discovery_chooses_newest_compatible_probed_python(tmp_path, monkeypatch):
    import platform
    import struct

    from evok import interpreters

    paths = [tmp_path / name for name in ("wrong-arch", "older", "newer", "conflict")]
    monkeypatch.setattr(interpreters, "_path_candidates", lambda: iter(paths))
    architecture = platform.machine().lower()
    current_bits = struct.calcsize("P") * 8
    facts = dict(zip(paths, (
        ("3.80.9", "other-arch"), ("3.80.1", architecture),
        ("3.80.4", architecture), ("3.80.5", architecture),
    ), strict=True))
    def inspect(path):
        version, machine = facts[path]
        return interpreters.Interpreter(path, [str(path), "cpython", version, sys.platform, machine, current_bits])

    monkeypatch.setattr(interpreters, "_inspect", inspect)
    (tmp_path / ".python-version").write_text("3.80\n", encoding="utf-8")
    selected = interpreters.select_interpreter(None, tmp_path, ">=3.80.1,<3.80.5")
    assert selected.executable == paths[2]


def test_exec_runs_installed_tools_and_keeps_the_caller_directory(
    wheel_index, tmp_path, capfd, monkeypatch
):
    wheel_index.add("example-pkg", "1.0")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="consumer"\ndependencies=["example-pkg"]\n'
    )
    assert main(["install", str(tmp_path), "--index-url", wheel_index.url]) == 0
    capfd.readouterr()
    app = tmp_path / "examples"
    app.mkdir()
    monkeypatch.chdir(app)
    (app / "show_args.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "assert Path(sys.prefix) == Path(os.environ['VIRTUAL_ENV'])\n"
        "print(Path.cwd().name, sys.argv[1:])\n"
        "raise SystemExit(7)\n"
    )
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "missing"))
    assert main(["exec", "example-pkg", "--flag"]) == 0
    assert capfd.readouterr().out.splitlines() == ["installed from a wheel"]
    assert main(["exec", "-m", "show_args", "--flag", "two words"]) == 7
    assert capfd.readouterr().out.splitlines() == ["examples ['--flag', 'two words']"]

    monkeypatch.chdir(tmp_path.parent)
    assert main(["exec", "--project", str(tmp_path), "example-pkg"]) == 0
    capfd.readouterr()
    assert main(["exec", "--project", str(tmp_path), "sh"]) == 1
    assert "unavailable in the locked environment" in capfd.readouterr().err
    assert main(["exec", "--project", str(tmp_path), "/bin/sh"]) == 1
    assert "installed command name" in capfd.readouterr().err


def test_tool_run_selects_a_distribution_entry_point(wheel_index, capfd):
    wheel_index.add("example-pkg", "1.0", ["another-pkg"])
    wheel_index.add("another-pkg", "1.0")
    command = ["tool", "run", "--index-url", wheel_index.url, "example-pkg==1.0"]
    assert main([*command, "example-pkg"]) == 0
    assert capfd.readouterr().out.strip() == "installed from a wheel"
    assert main([*command, "another-pkg"]) == 1
    assert "does not provide command" in capfd.readouterr().err


def test_tool_run_accepts_a_script_shipped_by_the_wheel(wheel_index, capfd):
    wheel_index.add("bundled-tool", "1.0", scripts={
        "bundled-run": "#!python\nimport sys\nprint(sys.argv[1:])\n",
    })
    command = ["tool", "run", "--index-url", wheel_index.url, "bundled-tool"]
    assert main([*command, "bundled-run", "--flag"]) == 0
    assert capfd.readouterr().out.strip() == "['--flag']"
    assert main([*command, "python", "--version"]) == 1
    assert "does not provide command" in capfd.readouterr().err


def test_tool_run_replays_offline_and_ignores_the_project(wheel_index, tmp_path, capfd, monkeypatch):
    wheel_index.add(
        "isolated-tool", "1.0",
        module_source=(
            "import importlib.util, os, sys\n"
            "from pathlib import Path\n"
            "def main():\n"
            "    assert Path(sys.prefix) == Path(os.environ['VIRTUAL_ENV'])\n"
            "    assert importlib.util.find_spec('project_only') is None\n"
            "    print(Path.cwd().name, sys.argv[1:])\n"
            "    return 7\n"
        ),
    )
    project = tmp_path / "caller"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "caller"\ndependencies = ["unavailable"]\n', encoding="utf-8",
    )
    (project / ".python-version").write_text("invalid!\n", encoding="utf-8")
    (project / "project_only.py").write_text("pass\n", encoding="utf-8")
    monkeypatch.chdir(project)
    monkeypatch.setenv("PYTHONPATH", str(project))
    command = [
        "--with-python", f"{sys.version_info.major}.{sys.version_info.minor}",
        "tool", "run", "--index-url", wheel_index.url, "isolated-tool==1.0",
        "isolated-tool", "--flag", "two words",
    ]
    assert main(command) == 7
    assert capfd.readouterr().out.strip() == "caller ['--flag', 'two words']"
    assert wheel_index.requests
    wheel_index.requests.clear()
    wheel_index.files.clear()
    wheel_index.responses.clear()
    assert main(command) == 7
    assert capfd.readouterr().out.strip() == "caller ['--flag', 'two words']"
    assert not wheel_index.requests
    assert not (project / "evok.lock").exists()
    assert not (project / ".evok").exists()
