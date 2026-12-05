import tomllib
from pathlib import Path

import evok
from evok.cli import main


def test_cli_init_and_scan(tmp_path: Path) -> None:
    proj_dir = tmp_path / "cli_proj"

    # Test ev init
    rc = main(["init", str(proj_dir), "--name", "cli-proj"])
    assert rc == 0
    project = tomllib.loads((proj_dir / "pyproject.toml").read_text())
    assert project["build-system"]["build-backend"] == "uv_build"
    assert project["build-system"]["requires"] == ["uv_build>=0.13.6,<0.14.0"]
    assert (proj_dir / "src" / "cli_proj" / "__init__.py").exists()

    # Add code with unused and missing deps
    code_file = proj_dir / "src" / "cli_proj" / "app.py"
    code_file.write_text("import yaml\nimport requests\n", encoding="utf-8")

    # Add pyproject declared dependency
    pyproject = proj_dir / "pyproject.toml"
    content = pyproject.read_text(encoding="utf-8").replace(
        "dependencies = []", 'dependencies = ["pyyaml>=6.0", "unused-lib>=1.0"]'
    )
    pyproject.write_text(content, encoding="utf-8")

    # Test ev scan
    rc_scan = main(["scan", str(proj_dir)])
    assert rc_scan == 0

    # Test ev prune
    rc_prune = main(["prune", str(proj_dir)])
    assert rc_prune == 0
    updated_toml = pyproject.read_text(encoding="utf-8")
    assert "unused-lib" not in updated_toml


def test_cli_info(capsys, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(evok, "__version__", "99.42.7")
    monkeypatch.setattr("evok.cache.default_cache_dir", lambda: tmp_path)
    rc = main(["info"])
    assert rc == 0
    assert capsys.readouterr().out.splitlines()[0] == "evok version:     99.42.7"


def test_cli_build(tmp_path: Path) -> None:
    proj_dir = tmp_path / "built_proj"
    main(["init", str(proj_dir), "--name", "built-proj"])

    rc = main(["build", str(proj_dir), "--zipapp"])
    assert rc == 0
    dist = proj_dir / "dist"
    assert (dist / "built_proj-0.1.0-py3-none-any.whl").exists()
    assert (dist / "built_proj-0.1.0.tar.gz").exists()
    assert (dist / "built_proj.pyz").exists()


def test_cli_resolve() -> None:
    rc = main(["resolve", "requests>=2.0", "rich"])
    assert rc == 0


def test_build_dry_run_shows_files_without_creating_output(tmp_path, capsys):
    project = tmp_path / "preview"
    assert main(["init", str(project)]) == 0
    capsys.readouterr()
    output = tmp_path / "custom"
    assert main(["build", str(project), "--dist", str(output), "--dry-run", "--zipapp"]) == 0
    preview = capsys.readouterr().out
    assert str(output / "preview-0.1.0-py3-none-any.whl") in preview
    assert "preview/__init__.py <- src/preview/__init__.py (package source or data)" in preview
    assert "PKG-INFO (generated)" in preview
    assert str(output / "preview.pyz") in preview
    assert not output.exists()
    assert not (project / "dist").exists()


def test_macos_app_dry_run_validates_bundle_inputs_without_running_a_compiler(tmp_path, capsys):
    config = tmp_path / "pyproject.toml"
    project = """[project]
name = "clownfish"
version = "1.0"

[tool.evok-build.macos-app]
entry-point = "clownfish:main"
bundle-name = "Clownfish"
bundle-id = "tech.wispsy.clownfish"
"""
    config.write_text(project)
    args = ["build", str(tmp_path), "--target", "macos-app", "--dry-run"]
    assert main(args) == 0
    assert "Clownfish.app" in capsys.readouterr().out
    assert not (tmp_path / "dist").exists()
    config.write_text(project + 'executable-name = "Clownfish"\n')
    assert main(args) == 1
    assert "distinct" in capsys.readouterr().err
