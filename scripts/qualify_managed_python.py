"""Exercise the installed Evok managed CPython lifecycle in a disposable directory."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from evok.venv_paths import python_path


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="evok-managed-python-") as temporary:
        root = Path(temporary)
        project = root / "project"
        project.mkdir()
        env = os.environ | {
            "PATH": os.defpath,
            "EVOK_PYTHON_DIR": str(root / "pythons"),
            "EVOK_CACHE_DIR": str(root / "cache"),
        }

        def ev(*arguments, status=0):
            result = subprocess.run(
                [sys.executable, "-I", "-m", "evok", *arguments],
                cwd=project, env=env, capture_output=True, text=True, timeout=180, check=False,
            )
            assert result.returncode == status, (arguments, result.stdout, result.stderr)
            return result

        assert ev("python", "list").stdout == ""
        available = ev("python", "list", "--available").stdout.splitlines()
        assert available == ["3.14.11", "3.13.18", "3.12.16", "3.11.18"]
        assert "unavailable offline" in ev("python", "install", "3.11", "--offline", status=1).stderr
        ev("python", "install", "3.11")
        installation = ev("python", "list").stdout.strip()
        version, executable = installation.split("\t")
        assert version == "3.11.18"
        assert Path(executable).is_relative_to(root / "pythons")
        ev("python", "install", "3.11.18", "--offline")
        assert ev("python", "list").stdout.strip() == installation
        ev("venv", f"--python{version}")
        ev("venv", "--python", version, "alternate environment")
        for destination in (project / ".venv", project / "alternate environment"):
            identity = subprocess.check_output([
                str(python_path(destination)), "-I", "-c",
                ("import json, platform, sys; "
                 "print(json.dumps([platform.python_version(), sys.prefix, sys.base_prefix]))"),
            ], text=True, timeout=30)
            runtime_version, prefix, base = json.loads(identity)
            assert runtime_version == version
            assert Path(prefix).resolve() == destination.resolve()
            assert Path(base).resolve() == (root / "pythons" / version).resolve()

        (project / "pyproject.toml").write_text(
            '[project]\nname = "managed-qualification"\nrequires-python = "==3.11.18"\n',
            encoding="utf-8",
        )
        (project / ".python-version").write_text("3.11.18\n", encoding="utf-8")
        (project / "check.py").write_text(
            "import json, platform, sys\n"
            "print(json.dumps([platform.python_version(), sys.base_prefix]))\n",
            encoding="utf-8",
        )
        ev("lock")
        lock = json.loads((project / "evok.lock").read_bytes())
        assert lock["target"]["target"]["python"] == version
        ev("sync")
        running_version, base = json.loads(ev("run", "check.py").stdout)
        assert running_version == version
        assert Path(base).resolve() == (root / "pythons" / version).resolve()

        ev("python", "remove", "3.11.18")
        assert ev("python", "list").stdout == ""
        assert not Path(executable).exists()
        assert "unavailable offline" in ev("python", "install", "3.11.18", "--offline", status=1).stderr
        print(f"Verified managed CPython {version} install, offline reuse, lock, sync, run, and removal")

        ev("python", "refresh")
        assert set(available) <= set(ev("python", "list", "--available").stdout.splitlines())
        for exact in available[:-1]:
            ev("python", "install", exact)
            ev("python", "install", exact, "--offline")
        installed = ev("python", "list").stdout.splitlines()
        assert [line.split("\t")[0] for line in installed] == available[:-1]
        ev("python", "remove", "3.13.18")
        assert ev("python", "list").stdout.splitlines() == [installed[0], installed[2]]
        print("Verified inventory refresh, installation, and offline reuse for CPython 3.12–3.14")


if __name__ == "__main__":
    main()
