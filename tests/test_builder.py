import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

import pytest
from evok_build import Builder

from evok.builder import build_sdist, build_wheel, build_zipapp


def test_build_wheel_and_sdist(tmp_path: Path) -> None:
    # Setup sample project
    proj_dir = tmp_path / "sample_project"
    proj_dir.mkdir()
    (proj_dir / "pyproject.toml").write_text(
        """[project]
name = "sample-proj"
version = "1.2.3"
description = "A sample package"
requires-python = ">=3.12"
dependencies = ["requests>=2.28"]
""",
        encoding="utf-8",
    )
    (proj_dir / "README.md").write_text("# Sample Proj\n", encoding="utf-8")
    src_dir = proj_dir / "src" / "sample_proj"
    src_dir.mkdir(parents=True)
    (src_dir / "__init__.py").write_text("GREETING = 'hello world'\n", encoding="utf-8")

    dist_dir = tmp_path / "dist"
    wheel = build_wheel(proj_dir, dist_dir)
    assert wheel.exists()
    assert wheel.name == "sample_proj-1.2.3-py3-none-any.whl"

    # Inspect wheel contents
    with zipfile.ZipFile(wheel, "r") as zf:
        namelist = zf.namelist()
        assert "sample_proj/__init__.py" in namelist
        assert "sample_proj-1.2.3.dist-info/METADATA" in namelist
        assert "sample_proj-1.2.3.dist-info/WHEEL" in namelist
        assert "sample_proj-1.2.3.dist-info/RECORD" in namelist

    sdist = build_sdist(proj_dir, dist_dir)
    assert sdist.exists()
    assert sdist.name == "sample_proj-1.2.3.tar.gz"


def test_build_zipapp(tmp_path: Path) -> None:
    src_dir = tmp_path / "app_src"
    src_dir.mkdir()
    (src_dir / "__main__.py").write_text("print('zipapp works')\n", encoding="utf-8")

    out_pyz = tmp_path / "app.pyz"
    build_zipapp(src_dir, out_pyz, main_entrypoint="__main__:None")
    assert out_pyz.exists()
    assert out_pyz.stat().st_size > 0


def test_build_plan_round_trips_resources_entry_points_and_sdist(tmp_path):
    project = tmp_path / "project"
    package = project / "lib" / "example" / "tools"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def main(): return 0\n")
    (package / "data.txt").write_text("example")
    (package / "notes.txt").write_text("sdist only")
    (project / "LICENSE").write_text("Example license")
    (project / "README.md").write_text("# Example\n")
    (project / "pyproject.toml").write_text(
        """[project]
name = "example-tools"
version = "1.2.0"
readme = "README.md"
license = "MIT"
license-files = ["LICENSE"]

[project.optional-dependencies]
Shell_Test = ["example-dep; python_version > '3.12'"]

[project.scripts]
example = "example.tools:main"

[tool.uv.build-backend]
module-root = "lib"
module-name = "example.tools"
wheel-exclude = ["notes.txt"]
"""
    )
    builder = Builder(project)
    wheel_plan = builder.plan("wheel")
    assert "example/tools/data.txt" in {entry.archive_path for entry in wheel_plan.files}
    assert not (project / "dist").exists()
    first_wheel = builder.execute(wheel_plan, tmp_path / "first")
    assert first_wheel.sha256 == builder.execute(wheel_plan, tmp_path / "repeat").sha256
    with zipfile.ZipFile(first_wheel.path) as wheel:
        dist_info = "example_tools-1.2.0.dist-info"
        assert wheel.getinfo(f"{dist_info}/RECORD").date_time == (1980, 1, 1, 0, 0, 0)
        assert wheel.read("example/tools/data.txt") == b"example"
        assert "example/tools/notes.txt" not in wheel.namelist()
        assert wheel.read(f"{dist_info}/entry_points.txt") == (
            b"[console_scripts]\nexample = example.tools:main\n"
        )
        metadata = BytesParser().parsebytes(wheel.read(f"{dist_info}/METADATA"))
        assert metadata["Provides-Extra"] == "shell-test"
        assert metadata["Requires-Dist"] == (
            "example-dep; (python_version > '3.12') and extra == 'shell-test'"
        )
    source = builder.plan("sdist")
    sdist = builder.execute(source, tmp_path / "first")
    assert sdist.sha256 == builder.execute(source, tmp_path / "repeat").sha256
    with tarfile.open(sdist.path) as archive:
        assert "example_tools-1.2.0/lib/example/tools/notes.txt" in archive.getnames()
        archive.extractall(tmp_path / "unpacked", filter="data")
    rebuilt = Builder(tmp_path / "unpacked" / "example_tools-1.2.0")
    assert first_wheel.sha256 == rebuilt.execute(rebuilt.plan("wheel")).sha256


def test_editable_wheel_preserves_prepared_metadata(tmp_path):
    package = tmp_path / "src" / "demo"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("temporary = True\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1"\n')
    builder = Builder(tmp_path)
    metadata = tmp_path / "metadata"
    dist_info = metadata / builder.prepare_metadata(builder.plan("editable"), metadata)
    (dist_info / "frontend.txt").write_text("additional data")
    args = {"metadata_directory": dist_info}
    artifact = builder.execute(builder.plan("editable"), **args)
    with zipfile.ZipFile(artifact.path) as wheel:
        assert "demo/__init__.py" not in wheel.namelist()
        assert ascii(str(package.parent)).encode() in wheel.read("demo.pth")
        assert wheel.read(f"{dist_info.name}/METADATA") == (dist_info / "METADATA").read_bytes()
        assert wheel.read(f"{dist_info.name}/frontend.txt") == b"additional data"


@pytest.mark.parametrize(
    ("group", "table"), [("console_scripts", "scripts"), ("gui_scripts", "gui-scripts")]
)
def test_reserved_entry_point_groups_require_their_own_tables(tmp_path, group, table):
    (tmp_path / "demo.py").touch()
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "1"\n'
        f'[project.entry-points.{group}]\ndemo = "demo:main"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as error:
        Builder(tmp_path).plan("wheel")
    assert str(error.value) == f"Use [project.{table}] instead of [project.entry-points.{group}]"


@pytest.mark.parametrize(
    ("name", "settings", "files", "expected"),
    [
        ("thing-stubs", "", ("thing-stubs/__init__.pyi",), ("thing-stubs/__init__.pyi",)),
        (
            "shared-plugins",
            'module-name = "shared"\nnamespace = true',
            ("shared/one/__init__.py", "shared/two/__init__.py"),
            ("shared/one/__init__.py", "shared/two/__init__.py"),
        ),
        (
            "shared-tools",
            'module-name = ["shared.tools", "tools"]\nmodule-root = ""',
            ("shared/tools/__init__.py", "tools/__init__.py"),
            ("shared/tools/__init__.py", "tools/__init__.py"),
        ),
    ],
)
def test_namespaces_and_stub_layouts(tmp_path, name, settings, files, expected):
    root = tmp_path if 'module-root = ""' in settings else tmp_path / "src"
    for filename in files:
        source = root / filename
        source.parent.mkdir(parents=True, exist_ok=True)
        source.touch()
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1"\n[tool.uv.build-backend]\n{settings}\n'
    )
    assert tuple(entry.archive_path for entry in Builder(tmp_path).plan("wheel").files) == expected


def test_source_inclusion_exclusion_and_wheel_data(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        """[project]
name = "example"
version = "1"

[tool.uv.build-backend]
source-include = ["docs/**", "typed/*.TXT"]
source-exclude = ["/docs/private/**"]
wheel-exclude = ["notes.txt"]
default-excludes = false
data = { scripts = "bin" }
"""
    )
    for name in (
        "src/example/__init__.py",
        "src/example/notes.txt",
        "src/example/preserved.pyc",
        "docs/guide.md",
        "docs/private/guide.md",
        "docs/nested/guide.md",
        "typed/notes.txt",
        "typed/guide.TXT",
        "bin/example",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    builder = Builder(tmp_path)
    assert {f.archive_path for f in builder.plan("wheel").files} == {
        "example/__init__.py",
        "example/preserved.pyc",
        "example-1.data/scripts/example",
    }
    assert {f.archive_path for f in builder.plan("sdist").files} == {
        "pyproject.toml",
        "src/example/__init__.py",
        "src/example/preserved.pyc",
        "src/example/notes.txt",
        "docs/guide.md",
        "docs/nested/guide.md",
        "typed/guide.TXT",
        "bin/example",
    }


def test_metadata_normalizes_version_and_preserves_static_fields(tmp_path):
    (tmp_path / "example").mkdir()
    (tmp_path / "example" / "__init__.py").touch()
    (tmp_path / "pyproject.toml").write_text(
        """[project]
name = "example"
version = "v01.2-RC01+Local_04"
authors = [{name = "Example Name", email = "example@example.com"}]
maintainers = [{name = "Release Team"}]
keywords = ["test", "code"]
urls = {Source = "https://example.com/source"}
import-names = ["example"]
license = {text = "First line\\nSecond line"}

[project.optional-dependencies]
build = ["demo @ https://example.com/a;b.whl ; python_version >= '3.12'"]
"""
    )
    builder = Builder(tmp_path)
    artifact = builder.execute(builder.plan("wheel"))
    stem = "example-1.2rc1+local.4"
    assert artifact.path.name == f"{stem}-py3-none-any.whl"
    with zipfile.ZipFile(artifact.path) as wheel:
        metadata = BytesParser().parsebytes(wheel.read(f"{stem}.dist-info/METADATA"))
    assert metadata["Author-email"] == "Example Name <example@example.com>"
    assert metadata["Maintainer"] == "Release Team"
    assert metadata["Keywords"] == "test,code"
    assert metadata["Import-Name"] == "example"
    assert metadata["Version"] == "1.2rc1+local.4"
    assert metadata["Requires-Dist"] == (
        "demo @ https://example.com/a;b.whl ; (python_version >= '3.12') and extra == 'build'"
    )
