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


def qualify_pinned_cache(python: Path) -> None:
    """Compare standalone and workspace cache output with the published backend."""
    with tempfile.TemporaryDirectory(prefix="evok-pinned-cache-") as temporary:
        outside = Path(temporary)
        project = outside / "project"
        module = project / "src/cache_fixture"
        module.mkdir(parents=True)
        (module / "__init__.py").write_text("value = 1\n", encoding="utf-8")
        (project / "pyproject.toml").write_text(
            '[project]\nname = "cache-fixture"\nversion = "1.0"\n[build-system]\n'
            'requires = ["evok-build==0.2.2", "packaging==26.4"]\n'
            'build-backend = "evok_build.backend"\n',
            encoding="utf-8",
        )
        reference = outside / "reference"
        run([
            "uv", "build", "--force-pep517", "--no-config", "--python", str(python),
            "--sdist", "--wheel", "--out-dir", str(reference),
        ], project)
        for scope in ("standalone", "workspace"):
            if scope == "workspace":
                (outside / "pyproject.toml").write_text(
                    '[tool.evok.workspace]\npackage = false\nmembers = ["project"]\n',
                    encoding="utf-8",
                )
            previous = None
            for kind, status in (("cold", "miss"), ("warm", "hit")):
                output = outside / f"{scope}-{kind}"
                receipt = outside / f"{scope}-{kind}.json"
                subprocess.run(
                    [str(python), "-I", "-m", "evok", "build", "--backend", "declared", "--cache",
                     "--dist", str(output), "--receipt", str(receipt)],
                    cwd=project, env=os.environ | {"EVOK_CACHE_DIR": str(outside / f"{scope}-cache")},
                    check=True, timeout=180,
                )
                artifacts = json.loads(receipt.read_bytes())["artifacts"]
                assert {item["target"] for item in artifacts} == {"wheel", "sdist"}
                inputs = {}
                for item in artifacts:
                    name = item["filename"]
                    assert (output / name).read_bytes() == (reference / name).read_bytes(), name
                    assert item["cache"] == status and item["input_sha256"], item
                    assert item["requirements"] == item["bootstrap_requirements"], item
                    assert [wheel[0] for wheel in item["requirements"]] == [
                        "evok_build-0.2.2-py3-none-any.whl", "packaging-26.4-py3-none-any.whl",
                    ], item
                    inputs[name] = item["input_sha256"]
                assert previous is None or inputs == previous
                previous = inputs
            print(f"Pinned {scope} backend cold and warm artifacts match uv", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--backend-directory", type=Path)
    parser.add_argument("--pinned-cache", action="store_true")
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
            if args.pinned_cache and artifact.suffix == ".whl":
                qualify_pinned_cache(python)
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
