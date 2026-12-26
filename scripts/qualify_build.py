"""Exercise each installed evok-build artifact through a standard build frontend."""

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path
from venv import EnvBuilder

from qualify import run

FIXTURE = """[build-system]
requires = ["evok-build>=0.2.0,<0.3.0"]
build-backend = "evok_build.backend"

[project]
name = "build-fixture"
version = "1.0"
description = "Fixture exercising standard package metadata"
requires-python = ">=3.11"
authors = [{name = "Build Team", email = "team@example.com"}]
keywords = ["fixture", "packaging"]
license = "MIT"
license-files = ["LICENSES/*.txt"]

[project.scripts]
build-fixture = "fixtures.build_fixture:main"

[tool.uv.build-backend]
module-name = ["fixtures.build_fixture", "fixture_typing-stubs"]
source-include = ["docs/**"]
source-exclude = ["scratch.txt"]
wheel-exclude = ["notes.txt"]
data = { data = "assets" }
"""


def compare_reference(project: Path, output: Path, outside: Path) -> None:
    """Compare package payloads against the uv_build reference on the same inputs."""
    reference = outside / "reference"
    shutil.copytree(project, reference)
    pyproject = reference / "pyproject.toml"
    pyproject.write_text(
        FIXTURE.replace('"evok-build>=0.2.0,<0.3.0"', '"uv_build>=0.13.6,<0.14.0"').replace(
            '"evok_build.backend"', '"uv_build"'
        ),
        encoding="utf-8",
    )
    reference_output = outside / "reference-dist"
    run(["uv", "build", "--out-dir", str(reference_output)], reference)
    suffix = "build_fixture-1.0-py3-none-any.whl"
    with (
        zipfile.ZipFile(output / suffix) as candidate,
        zipfile.ZipFile(reference_output / suffix) as baseline,
    ):
        payloads = []
        for archive in (candidate, baseline):
            payloads.append(
                {
                    name: archive.read(name)
                    for name in archive.namelist()
                    if not name.endswith("/")
                    and (".dist-info/" not in name or ".dist-info/licenses/" in name)
                }
            )
        assert payloads[0] == payloads[1]
        prefix = "build_fixture-1.0.dist-info/"
        parser = BytesParser()
        left, right = (
            parser.parsebytes(archive.read(prefix + "METADATA"))
            for archive in (candidate, baseline)
        )
        for field in (
            "Name", "Version", "Summary", "Author-email", "Keywords", "Requires-Python",
            "License-Expression", "License-File",
        ):
            assert str(left[field]).replace(", ", ",") == str(right[field]).replace(", ", ",")

    sources = []
    for folder in (output, reference_output):
        with tarfile.open(folder / "build_fixture-1.0.tar.gz") as source:
            files = {}
            for entry in source:
                if not entry.isfile():
                    continue
                name = entry.name.split("/", 1)[1]
                if name not in {"pyproject.toml", "pyproject.toml.orig", "PKG-INFO"}:
                    files[name] = source.extractfile(entry).read()
            sources.append(files)
    assert sources[0] == sources[1]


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
            EnvBuilder(with_pip=True).create(environment)
            scripts = environment / ("Scripts" if os.name == "nt" else "bin")
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            pip = [str(python), "-I", "-m", "pip", "--disable-pip-version-check"]
            run([*pip, "install", "--no-index", "--no-deps", str(artifact)], outside)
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
            package = project / "src" / "fixtures" / "build_fixture"
            package.mkdir(parents=True)
            (project / "pyproject.toml").write_text(FIXTURE, encoding="utf-8")
            (package / "__init__.py").write_text(
                "from importlib.resources import files\n\n"
                'def main():\n    print(files(__package__).joinpath("data.txt").read_text())\n',
                encoding="utf-8",
            )
            (package / "data.txt").write_text("fixture installed", encoding="utf-8")
            (package / "notes.txt").touch()
            (package / "scratch.txt").touch()
            for relative, content in {
                "docs/guide.md": "fixture guide",
                "assets/fixture-data.txt": "fixture data",
                "LICENSES/MIT.txt": "fixture license",
                "src/fixture_typing-stubs/__init__.pyi": "def fixture() -> int: ...\n",
            }.items():
                path = project / relative
                path.parent.mkdir(parents=True)
                path.write_text(content, encoding="utf-8")
            output = outside / "dist"
            run(
                [
                    "uv",
                    "build",
                    "--offline",
                    "--no-build-isolation",
                    "--python",
                    str(python),
                    "--out-dir",
                    str(output),
                ],
                project,
            )
            if artifact == wheels[0]:
                compare_reference(project, output, outside)
            wheel = output / "build_fixture-1.0-py3-none-any.whl"
            with (
                zipfile.ZipFile(wheel) as archive,
                tarfile.open(output / "build_fixture-1.0.tar.gz") as source,
            ):
                timestamp = archive.getinfo("build_fixture-1.0.dist-info/RECORD").date_time
                assert timestamp == (1980, 1, 1, 0, 0, 0), timestamp
                assert "fixtures/build_fixture/notes.txt" not in archive.namelist()
                prefix = "build_fixture-1.0/"
                assert prefix + "docs/guide.md" in source.getnames()
                assert prefix + "src/fixtures/build_fixture/notes.txt" in source.getnames()
                assert prefix + "src/fixtures/build_fixture/scratch.txt" not in source.getnames()
            offline = ["--no-index", "--find-links", str(directory), "--no-deps"]
            installable = wheel if artifact == wheels[0] else output / "build_fixture-1.0.tar.gz"
            run([*pip, "install", *offline, str(installable)], outside)
            command = scripts / ("build-fixture.exe" if os.name == "nt" else "build-fixture")
            result = subprocess.run(
                [str(command)], cwd=outside, check=True, capture_output=True, text=True, timeout=15
            )
            assert result.stdout.strip() == "fixture installed"
            run(
                [
                    str(python), "-I", "-c",
                    (
                        "from importlib.metadata import distribution; "
                        "dist = distribution('build-fixture'); "
                        "assert dist.locate_file('fixture_typing-stubs/__init__.pyi').is_file(); "
                        "assert dist.read_text('licenses/LICENSES/MIT.txt') == 'fixture license'"
                    ),
                ],
                outside,
            )
            run(
                [
                    *pip,
                    "install",
                    *offline,
                    "--force-reinstall",
                    "--editable",
                    str(project),
                ],
                outside,
            )
            (package / "data.txt").write_text("editable source", encoding="utf-8")
            result = subprocess.run(
                [str(command)], cwd=outside, check=True, capture_output=True, text=True, timeout=15
            )
            assert result.stdout.strip() == "editable source"
        print(f"Qualified {artifact.name}")


if __name__ == "__main__":
    main()
