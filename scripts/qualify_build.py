"""Exercise each installed evok-build artifact through a standard build frontend."""

import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from configparser import ConfigParser
from email.parser import BytesParser
from pathlib import Path
from venv import EnvBuilder

from qualify import run

REFERENCE_VERSION = "0.13.9"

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
dependencies = ["base-package>=2; python_full_version >= '3.12'"]

[project.scripts]
build-fixture = "fixtures.build_fixture:main"

[project.gui-scripts]
build-fixture-gui = "fixtures.build_fixture:main"

[project.entry-points."build_fixture.plugins"]
example = "fixtures.build_fixture:main"

[project.optional-dependencies]
test-tools = ["fixture-test>=1", "fixture-win; sys_platform == 'win32'"]

[tool.uv.build-backend]
module-name = ["fixtures.build_fixture", "fixture_typing-stubs"]
source-include = ["docs/**"]
source-exclude = ["scratch.txt"]
wheel-exclude = ["notes.txt"]
data = { data = "assets" }
"""


def wheel_payload(archive: zipfile.ZipFile) -> dict[str, bytes]:
    return {
        name: archive.read(name)
        for name in archive.namelist()
        if not name.endswith("/")
        and (".dist-info/" not in name or ".dist-info/licenses/" in name)
    }


def pip_command(python: Path) -> list[str]:
    # Reference ZIP entries may use the legacy filename encoding. Load it
    # before pip freezes imports while installing files on Windows.
    return [
        str(python), "-I", "-c",
        "import encodings.cp437, runpy; runpy.run_module('pip', run_name='__main__', alter_sys=True)",
        "--disable-pip-version-check",
    ]


def reference_project(project: Path, outside: Path) -> Path:
    reference = outside / "reference"
    shutil.copytree(project, reference)
    pyproject = reference / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8")
        .replace('"evok-build>=0.2.0,<0.3.0"', f'"uv_build=={REFERENCE_VERSION}"')
        .replace('"evok_build.backend"', '"uv_build"'),
        encoding="utf-8",
    )
    return reference


def build_pair(project: Path, output: Path, options: list[str]) -> None:
    """Build a wheel directly and from the sdist, then check the installed payload."""
    run(["uv", "build", *options, "--sdist", "--wheel", "--out-dir", str(output)], project)
    sdist, = output.glob("*.tar.gz")
    direct, = output.glob("*.whl")
    rebuilt = output / "rebuilt"
    run(["uv", "build", *options, "--wheel", str(sdist), "--out-dir", str(rebuilt)], project)
    with zipfile.ZipFile(direct) as original, zipfile.ZipFile(rebuilt / direct.name) as replay:
        assert wheel_payload(original) == wheel_payload(replay), project


def metadata_snapshot(read, *, prefix: str = "") -> tuple:
    metadata = BytesParser().parsebytes(read(prefix + "METADATA"))
    entries = ConfigParser(interpolation=None)
    entries.optionxform = str
    try:
        entries.read_string(read(prefix + "entry_points.txt").decode())
    except (FileNotFoundError, KeyError):
        pass
    fields = {}
    for field in (
        "Name", "Version", "Summary", "Author-email", "Keywords", "Requires-Python",
        "License-Expression", "License-File", "Provides-Extra", "Requires-Dist",
    ):
        values = [str(value) for value in metadata.get_all(field, ())]
        if field == "Keywords":
            values = [value.replace(", ", ",") for value in values]
        elif field == "Requires-Dist":
            values = [
                re.sub(r"\(([^()]+)\)", r"\1", value.replace("'", '"')).replace(" ", "")
                for value in values
            ]
        fields[field] = sorted(values)
    return fields, {group: dict(entries[group]) for group in entries.sections()}


def prepared_metadata(
    project: Path, outside: Path, python: Path, backend: str, *, target: str = "wheel",
) -> Path:
    prepared = outside / "prepared-metadata"
    output = outside / "prepared-dist"
    prepared.mkdir()
    output.mkdir()
    run(
        [
            str(python), "-I", "-c",
            (
                "import importlib, os, pathlib, sys; "
                "scripts = str(pathlib.Path(sys.executable).parent); "
                "os.environ['PATH'] = scripts + os.pathsep + os.environ.get('PATH', ''); "
                "backend = importlib.import_module(sys.argv[1]); "
                "metadata = pathlib.Path(sys.argv[2]); "
                "target = sys.argv[4]; "
                "dist_info = getattr(backend, 'prepare_metadata_for_build_' + target)(str(metadata)); "
                "getattr(backend, 'build_' + target)(sys.argv[3], metadata_directory=str(metadata / dist_info))"
            ),
            backend, str(prepared), str(output), target,
        ],
        project,
    )
    dist_info, = prepared.glob("*.dist-info")
    wheel, = output.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        for path in dist_info.rglob("*"):
            if path.is_file() and path != dist_info / "RECORD":
                name = path.relative_to(prepared).as_posix()
                assert archive.read(name) == path.read_bytes(), name
    return dist_info


def qualify_editable(project: Path, outside: Path, python: Path) -> None:
    config = project / "pyproject.toml"
    source = project / "src/fixtures/build_fixture"
    data = source / "data.txt"
    command = python.parent / ("build-fixture.exe" if os.name == "nt" else "build-fixture")
    pip = pip_command(python)

    def install():
        env = os.environ | {
            "PATH": str(python.parent) + os.pathsep + os.environ.get("PATH", os.defpath),
        }
        subprocess.run(
            [*pip, "install", "--no-index", "--no-deps", "--no-build-isolation", "-e", str(project)],
            cwd=outside, env=env, check=True, timeout=180,
        )

    def check(expected_output, version, entry_point):
        result = subprocess.run(
            [str(command)], cwd=outside, check=True, capture_output=True, text=True, timeout=15
        )
        assert result.stdout.strip() == expected_output
        run(
            [
                str(python), "-I", "-c",
                (
                    "import sys; from importlib.metadata import distribution; "
                    "dist = distribution('build-fixture'); assert dist.version == sys.argv[1]; "
                    "entry, = dist.entry_points.select(group='console_scripts', name='build-fixture'); "
                    "assert entry.value == 'fixtures.build_fixture:' + sys.argv[2]; "
                    "assert entry.load().__module__ == 'fixtures.build_fixture'"
                ),
                version, entry_point,
            ],
            outside,
        )

    data.write_text("regular source edit", encoding="utf-8")
    check("fixture installed", "1.0", "main")
    data.write_text("fixture installed", encoding="utf-8")
    install()
    check("fixture installed", "1.0", "main")
    data.write_text("editable data", encoding="utf-8")
    implementation = source / "__init__.py"
    with implementation.open("a", encoding="utf-8") as stream:
        stream.write("\ndef replacement():\n    print('updated entry point')\n")
    config.write_text(
        config.read_text(encoding="utf-8")
        .replace('version = "1.0"', 'version = "1.1"')
        .replace('build-fixture = "fixtures.build_fixture:main"',
                 'build-fixture = "fixtures.build_fixture:replacement"'),
        encoding="utf-8",
    )
    check("editable data", "1.0", "main")
    install()
    check("updated entry point", "1.1", "replacement")


def compare_reference(
    project: Path, output: Path, outside: Path, *, python: Path | None = None,
) -> None:
    """Compare package payloads against the pinned PEP 517 reference."""
    reference = reference_project(project, outside)
    reference_output = outside / "reference-dist"
    build_pair(reference, reference_output, ["--force-pep517"])
    suffix = "build_fixture-1.0-py3-none-any.whl"
    with (
        zipfile.ZipFile(output / suffix) as candidate,
        zipfile.ZipFile(reference_output / suffix) as baseline,
    ):
        assert wheel_payload(candidate) == wheel_payload(baseline), project
        prefix = "build_fixture-1.0.dist-info/"
        left, right = (
            metadata_snapshot(archive.read, prefix=prefix)
            for archive in (candidate, baseline)
        )
        assert left == right, (left, right)
    if python is not None:
        for source, backend in ((project, "evok_build.backend"), (reference, "uv_build")):
            case = outside / backend
            case.mkdir()
            for target in ("wheel", "editable"):
                mode = case / target
                mode.mkdir()
                dist_info = prepared_metadata(source, mode, python, backend, target=target)
                assert metadata_snapshot(
                    lambda name, root=dist_info: (root / name).read_bytes()
                ) == left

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
    if python is not None:
        pip = pip_command(python)
        run([*pip, "install", "--no-index", "--no-deps", str(reference_output / suffix)], outside)
        qualify_editable(reference, outside, python)
        run([*pip, "uninstall", "--yes", "build-fixture"], outside)


def qualify_layouts(outside: Path, options: list[str], *, reference: bool) -> None:
    module_fixture = FIXTURE.partition("[project.scripts]")[0]
    module_fixture = module_fixture.replace('license-files = ["LICENSES/*.txt"]\n', "")
    module_fixture += """
[tool.uv.build-backend]
source-include = ["docs/**/*.md"]
source-exclude = ["**/skip*.txt"]
wheel-exclude = ["**/scratch"]
"""
    for folder in ("", "lib/python"):
        case = outside / ("explicit" if folder else "flat")
        project = case / "project"
        package = project / folder / "build_fixture"
        package.mkdir(parents=True)
        (project / "pyproject.toml").write_text(
            module_fixture + f'module-root = "{folder}"\n', encoding="utf-8"
        )
        for path, content in {
            package / "__init__.py": "",
            package / "data" / "skip-one.txt": "source exclusion",
            package / "data" / "Skip-other.txt": "case-sensitive match",
            package / "data" / "scratch" / "sub" / "keep.txt": "wheel exclusion",
            package / "data" / "resource.txt": "included in both",
            project / "docs" / "guide.md": "zero directories matched",
            project / "docs" / "deep" / "chapter.md": "one directory matched",
            project / "docs" / "deep" / "upper.MD": "case-sensitive include",
        }.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        output = case / "dist"
        build_pair(project, output, options)
        wheel, = output.glob("*.whl")
        sdist, = output.glob("*.tar.gz")
        with zipfile.ZipFile(wheel) as archive, tarfile.open(sdist) as source:
            package_files = {
                "build_fixture/__init__.py",
                "build_fixture/data/Skip-other.txt",
                "build_fixture/data/resource.txt",
            }
            assert wheel_payload(archive).keys() == package_files
            assert {
                entry.name.split("/", 1)[1] for entry in source if entry.isfile()
            } == {
                "pyproject.toml", "PKG-INFO", "docs/guide.md", "docs/deep/chapter.md",
                *(
                    (Path(folder) / name).as_posix()
                    for name in (*package_files, "build_fixture/data/scratch/sub/keep.txt")
                ),
            }
        if reference:
            compare_reference(project, output, case)

    invalid = outside / "invalid"
    invalid.mkdir()
    (invalid / "pyproject.toml").write_text(
        module_fixture + 'module-root = "missing-root"\n', encoding="utf-8"
    )
    cases = [(invalid, options)]
    if reference:
        cases.append((reference_project(invalid, outside / "invalid-baseline"), ["--force-pep517"]))
    for project, flags in cases:
        result = subprocess.run(
            ["uv", "build", *flags, "--wheel"],
            cwd=project, capture_output=True, text=True, check=False, timeout=180,
        )
        assert result.returncode and "missing-root" in result.stderr, result.stderr


def main():
    directory = Path(sys.argv[1]).resolve()
    wheels = list(directory.glob("*.whl"))
    sdists = list(directory.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise ValueError("Select one backend wheel and one backend sdist")
    print(f"Comparing file payloads with uv_build {REFERENCE_VERSION}", flush=True)
    for artifact in (*wheels, *sdists):
        with tempfile.TemporaryDirectory(prefix="evok-build-installed-") as temporary:
            outside = Path(temporary)
            environment = outside / "env"
            EnvBuilder(with_pip=True).create(environment)
            scripts = environment / ("Scripts" if os.name == "nt" else "bin")
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            pip = pip_command(python)
            run([*pip, "install", "--no-index", "--no-deps", str(artifact)], outside)
            run(
                [
                    str(python),
                    "-I",
                    "-c",
                    (
                        "import evok_build.backend; "
                        "from importlib.metadata import distribution; "
                        "from importlib.util import find_spec; "
                        "assert not distribution('evok-build').requires; "
                        "assert all(find_spec(module) is None for module in "
                        "('evok', 'packaging', 'PyInstaller', 'nuitka'))"
                    ),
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
            options = ["--offline", "--no-build-isolation", "--python", str(python)]
            build_pair(project, output, options)
            if artifact == wheels[0]:
                run([*pip, "install", "--only-binary=:all:", f"uv-build=={REFERENCE_VERSION}"], outside)
                compare_reference(project, output, outside, python=python)
            qualify_layouts(outside, options, reference=artifact == wheels[0])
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
            qualify_editable(project, outside, python)
        print(f"Qualified {artifact.name}")


if __name__ == "__main__":
    main()
