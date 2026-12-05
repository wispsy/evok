"""Exercise each installed evok-build artifact through a standard build frontend."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from qualify import run

FIXTURE = """[build-system]
requires = ["evok-build>=0.1.0,<0.2.0"]
build-backend = "evok_build.backend"

[project]
name = "build-fixture"
version = "1.0"

[project.scripts]
build-fixture = "build_fixture:main"
"""


def main():
    directory = Path(sys.argv[1]).resolve()
    wheels = list(directory.glob("*.whl"))
    sdists = list(directory.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise ValueError("Select one backend wheel and one backend sdist")
    for artifact in (*wheels, *sdists):
        with tempfile.TemporaryDirectory(prefix="evok-build-installed-") as temporary:
            outside = Path(temporary)
            environment = outside / "env"
            run(["uv", "venv", str(environment), "--python", sys.executable], outside)
            scripts = environment / ("Scripts" if os.name == "nt" else "bin")
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            run(
                ["uv", "pip", "install", "--python", str(python), "--no-deps", str(artifact)],
                outside,
            )
            run(
                [
                    str(python),
                    "-I",
                    "-c",
                    "import evok_build, importlib.util; assert importlib.util.find_spec('evok') is None",
                ],
                outside,
            )
            project = outside / "project"
            package = project / "src" / "build_fixture"
            package.mkdir(parents=True)
            (project / "pyproject.toml").write_text(FIXTURE, encoding="utf-8")
            (package / "__init__.py").write_text(
                "from importlib.resources import files\n\n"
                'def main():\n    print(files(__package__).joinpath("data.txt").read_text())\n',
                encoding="utf-8",
            )
            (package / "data.txt").write_text("fixture installed", encoding="utf-8")
            output = outside / "dist"
            run(
                [
                    "uv",
                    "build",
                    "--no-build-isolation",
                    "--python",
                    str(python),
                    "--out-dir",
                    str(output),
                ],
                project,
            )
            wheel = output / "build_fixture-1.0-py3-none-any.whl"
            run(["uv", "pip", "install", "--python", str(python), str(wheel)], outside)
            command = scripts / ("build-fixture.exe" if os.name == "nt" else "build-fixture")
            result = subprocess.run(
                [str(command)], cwd=outside, check=True, capture_output=True, text=True, timeout=15
            )
            assert result.stdout.strip() == "fixture installed"
        print(f"Qualified {artifact.name}")


if __name__ == "__main__":
    main()
