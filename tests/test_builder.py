import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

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
