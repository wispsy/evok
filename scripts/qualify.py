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
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_TESTS = (
    "tests/test_builder.py", "tests/test_cli.py", "tests/test_project_env.py", "tests/test_install.py",
    "tests/test_run.py", "tests/test_artifact_cache.py", "tests/test_wheel_tags.py",
    "tests/test_wheel_install.py", "tests/test_workspace.py::test_workspace_member_patterns_are_case_sensitive",
    "tests/test_declared_build.py::test_declared_build_extends_isolated_requirements_and_validates_metadata",
    "tests/test_build_cache.py::test_declared_cache_rechecks_local_bootstrap_wheels",
    "tests/test_build_cache.py::test_declared_cache_uses_verified_workspace_backend",
    "tests/test_isolated_cache.py",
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


def wheel_members(path: Path) -> dict[str, tuple[int, bytes]]:
    with zipfile.ZipFile(path) as wheel:
        return {
            info.filename: (info.external_attr >> 16 & 0o111, wheel.read(info))
            for info in wheel.infolist() if not info.is_dir()
        }


def qualify_pinned_cache(python: Path) -> None:
    """Compare cached output with independent builds using the published wheels."""
    wheels = {
        "evok-build": (
            "evok_build-0.2.2-py3-none-any.whl",
            "80487c6b32f6600e401c4cc42174f3641552d2d48a548f06bdaf81d1b1c1b3d0",
        ),
        "packaging": (
            "packaging-26.4-py3-none-any.whl",
            "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2",
        ),
    }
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
        uv_build = [
            "uv", "build", "--force-pep517", "--no-config", "--python", str(python),
            "--sdist", "--wheel",
        ]
        run([*uv_build, "--out-dir", str(reference)], project)
        for scope in ("standalone", "workspace", "named", "local", "member"):
            workspace = '[tool.evok.workspace]\npackage = false\nmembers = ["project"]\n'
            index_args = []
            if scope == "named":
                workspace += (
                    '[tool.evok.indexes]\npublished = "https://pypi.org/simple/"\n'
                    '[tool.evok.sources]\nevok-build = { index = "published" }\n'
                    'packaging = { index = "published" }\n'
                )
            if scope == "local":
                wheelhouse = outside / "wheels"
                wheelhouse.mkdir()
                workspace += '[tool.evok.sources]\n'
                for name, (filename, digest) in wheels.items():
                    cached = outside / "standalone-cache" / "artifacts" / "sha256" / f"{digest}.whl"
                    shutil.copyfile(cached, wheelhouse / filename)
                    workspace += f'{name} = {{ path = "wheels/{filename}", sha256 = "{digest}" }}\n'
                reference = outside / "local-reference"
                run([
                    *uv_build, "--no-index", "--find-links", str(wheelhouse),
                    "--out-dir", str(reference),
                ], project)
            if scope == "member":
                member = outside / "be"
                reference_member = outside / "ref-be"
                shutil.copytree(
                    ROOT / "packages/evok-build", member,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "dist", ".evok"),
                )
                shutil.copytree(member, reference_member)
                member_wheels = outside / "mw"
                run([
                    "uv", "build", "--force-pep517", "--no-config", "--no-index", "--python",
                    str(python), "--wheel", "--out-dir", str(member_wheels),
                ], reference_member)
                filename, _ = wheels["evok-build"]
                built_wheel = member_wheels / filename
                assert wheel_members(built_wheel) == wheel_members(outside / "wheels" / filename)
                digest = hashlib.sha256(built_wheel.read_bytes()).hexdigest()
                packaging, checksum = wheels["packaging"]
                shutil.copyfile(outside / "wheels" / packaging, member_wheels / packaging)
                workspace = (
                    '[tool.evok.workspace]\npackage = false\nmembers = ["project", "be"]\n'
                    '[tool.evok.sources]\nevok-build = { workspace = true }\n'
                    f'packaging = {{ path = "mw/{packaging}", sha256 = "{checksum}" }}\n'
                )
                reference = outside / "member-ref"
                run([
                    *uv_build, "--no-index", "--find-links", str(member_wheels),
                    "--out-dir", str(reference),
                ], project)
            if scope in {"named", "local", "member"}:
                index_args = ["--index-url", "http://127.0.0.1:1/simple/"]
            if scope != "standalone":
                (outside / "pyproject.toml").write_text(workspace, encoding="utf-8")
            previous = None
            for kind, status in (("cold", "miss"), ("warm", "hit")):
                output = outside / f"{scope}-{kind}"
                receipt = outside / f"{scope}-{kind}.json"
                subprocess.run(
                    [str(python), "-I", "-m", "evok", "build", "--backend", "declared", "--cache",
                     "--dist", str(output), "--receipt", str(receipt), *index_args],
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
                    expected = [(filename, digest), wheels["packaging"]] if scope == "member" else list(wheels.values())
                    assert [tuple(wheel) for wheel in item["requirements"]] == expected, item
                    if scope == "member":
                        source, = item["workspace_requirements"]
                        assert (source["path"], source["filename"], source["sha256"]) == ("be", filename, digest)
                        assert source["pyproject_sha256"] == hashlib.sha256(
                            (member / "pyproject.toml").read_bytes()
                        ).hexdigest()
                    inputs[name] = item["input_sha256"]
                assert previous is None or inputs == previous
                previous = inputs
            print(f"Pinned {scope} backend cold and warm artifacts match uv", flush=True)


def qualify_isolated_cache(python: Path) -> None:
    """Compare isolated cold and warm artifacts with uv on the same inputs."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("UV_")}
    env.update(SOURCE_DATE_EPOCH="1700000000", UV_PYTHON_DOWNLOADS="never")
    with tempfile.TemporaryDirectory(prefix="evok-ic-") as temporary:
        outside = Path(temporary)
        env["UV_CACHE_DIR"] = str(outside / "uv-cache")
        for name, backend, pins in (
            ("flit", "flit_core.buildapi", ["flit-core==3.12.0"]),
            ("uv", "uv_build", ["uv-build==0.13.9"]),
            ("hatch", "hatchling.build", [
                "hatchling==1.27.0", "packaging==26.4", "pathspec==0.12.1", "pluggy==1.7.0",
                "trove-classifiers==2025.5.9.12",
            ]),
        ):
            project = outside / name
            module = project / "src/cache_fixture"
            module.mkdir(parents=True)
            (module / "__init__.py").write_text("value = 1\n", encoding="utf-8")
            (project / "pyproject.toml").write_text(
                '[project]\nname="cache-fixture"\nversion="1.0"\n'
                'description="An isolated cache fixture"\nrequires-python=">=3.11"\n[build-system]\n'
                f'requires={json.dumps(pins)}\nbuild-backend="{backend}"\n', encoding="utf-8",
            )
            reference = outside / f"{name}-ref"
            subprocess.run([
                "uv", "build", "--force-pep517", "--no-config", "--python", str(python),
                "--wheel", "--sdist", "--out-dir", str(reference),
            ], cwd=project, env=env, check=True, timeout=180)
            previous = None
            for status in ("miss", "hit"):
                output = outside / f"{name}-{status}"
                receipt = output.with_suffix(".json")
                subprocess.run([
                    str(python), "-I", "-m", "evok", "build", "--backend", "declared", "--cache",
                    "--dist", str(output), "--receipt", str(receipt),
                ], cwd=project, env=env | {"EVOK_CACHE_DIR": str(outside / f"{name}-cache")},
                    check=True, timeout=180)
                report = json.loads(receipt.read_bytes())
                assert report["backend"] == backend and {item["target"] for item in report["artifacts"]} == {"wheel", "sdist"}
                identities = {}
                for item in report["artifacts"]:
                    filename = item["filename"]
                    assert (output / filename).read_bytes() == (reference / filename).read_bytes(), filename
                    assert item["cache"] == status and item["input_sha256"], item
                    assert len(item["requirements"]) == len(pins) and item["requirements"] == item["bootstrap_requirements"], item
                    identities[filename] = item["input_sha256"], item["requirements"]
                assert previous is None or identities == previous
                previous = identities
            print(f"Pinned {backend} cold and warm artifacts match uv", flush=True)
        for name, backend, pins, configuration in (
            ("setuptools", "setuptools.build_meta", ["setuptools==80.9.0"], ""),
            ("flit-custom", "flit_core.buildapi", ["flit-core==3.12.0"], '[tool.flit.module]\nname="cache_fixture"\n'),
        ):
            project = outside / name
            shutil.copytree(outside / "flit", project)
            manifest = project / "pyproject.toml"
            manifest.write_text(
                '[project]\nname="cache-fixture"\nversion="1.0"\n'
                'description="An isolated cache fixture"\nrequires-python=">=3.11"\n[build-system]\n'
                f'requires={json.dumps(pins)}\nbuild-backend="{backend}"\n{configuration}',
                encoding="utf-8",
            )
            cache = outside / f"{name}-cache"
            for attempt in range(2):
                output = outside / f"{name}-{attempt}"
                report = output.with_suffix(".json")
                subprocess.run([
                    str(python), "-I", "-m", "evok", "build", "--backend", "declared", "--cache",
                    "--dist", str(output), "--receipt", str(report),
                ], cwd=project, env=env | {"EVOK_CACHE_DIR": str(cache)}, check=True, timeout=180)
                receipt = json.loads(report.read_bytes())
                assert receipt["backend"] == backend and receipt["cache"] == "disabled"
                assert {item["target"] for item in receipt["artifacts"]} == {"wheel", "sdist"}
                for item in receipt["artifacts"]:
                    assert item["cache"] == "disabled" and item["input_sha256"] is None, item
                    assert hashlib.sha256((output / item["filename"]).read_bytes()).hexdigest() == item["sha256"]
                assert not (cache / "builds").exists()
            print(f"{backend} uses the ordinary isolated build on both fallback runs", flush=True)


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
                qualify_isolated_cache(python)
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
