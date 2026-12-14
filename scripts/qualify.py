"""Qualify the exact installed wheel and sdist outside the checkout."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_TESTS = (
    "tests/test_builder.py", "tests/test_cli.py", "tests/test_project_env.py", "tests/test_install.py",
    "tests/test_run.py", "tests/test_artifact_cache.py", "tests/test_wheel_tags.py",
    "tests/test_wheel_install.py", "tests/test_workspace.py::test_workspace_member_patterns_are_case_sensitive",
    "tests/test_declared_build.py::test_declared_build_extends_isolated_requirements_and_validates_metadata",
)


def run(command, cwd):
    return subprocess.run(command, cwd=cwd, check=True, timeout=180)


def backend_wheels(directory: Path | None) -> list[str]:
    if directory is None:
        return []
    wheels = list(directory.resolve().glob("evok_build-*.whl"))
    if len(wheels) != 1:
        raise ValueError("Select exactly one local evok-build wheel")
    return [str(wheels[0])]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--backend-directory", type=Path)
    args = parser.parse_args()
    directory = args.directory.resolve()
    backend = backend_wheels(args.backend_directory)
    artifacts = sorted([*directory.glob("*.whl"), *directory.glob("*.tar.gz")])
    if len(artifacts) != 2:
        raise ValueError("Select one wheel and one sdist")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    for artifact in artifacts:
        with tempfile.TemporaryDirectory(prefix="evok-installed-") as temporary:
            outside = Path(temporary)
            for folder in ("tests", "scripts", "packaging"):
                shutil.copytree(
                    ROOT / folder,
                    outside / folder,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
            shutil.copy2(ROOT / "pyproject.toml", outside / "pyproject.toml")
            environment = outside / "env"
            run(["uv", "venv", str(environment), "--python", sys.executable], outside)
            scripts = environment / ("Scripts" if os.name == "nt" else "bin")
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(python),
                    str(artifact),
                    *backend,
                    *project["dependency-groups"]["test"],
                ],
                outside,
            )
            run(
                [
                    str(python),
                    "-I",
                    "-c",
                    "import evok; from pathlib import Path; import sys; assert Path(evok.__file__).is_relative_to(sys.prefix)",
                ],
                outside,
            )
            tests = WINDOWS_TESTS if os.name == "nt" else ("tests",)
            run([str(python), "-I", "-m", "pytest", "--import-mode=importlib", "-q", *tests], outside)
            for name in ("ev", "evok"):
                command = scripts / (name + ".exe" if os.name == "nt" else name)
                for flag in ("--version", "-v"):
                    result = subprocess.run(
                        [str(command), flag],
                        cwd=outside,
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    assert result.stdout.strip() == "evok " + project["project"]["version"]
                result = subprocess.run(
                    [str(command), "info"], cwd=outside, capture_output=True, text=True, check=True
                )
                assert (
                    result.stdout.splitlines()[0]
                    == "evok version:     " + project["project"]["version"]
                )
            run(["uv", "pip", "check", "--python", str(python)], outside)
        print(
            json.dumps(
                {
                    "artifact": artifact.name,
                    "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                    "python": sys.version.split()[0],
                    "platform": sys.platform,
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
