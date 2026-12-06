import tomllib

import pytest

from evok.cli import main
from evok.project_edit import plan_dependency_edit


def test_edit_preserves_other_arrays_comments_and_line_endings(tmp_path, capsys):
    text = """[project]
name = "provider"
dependencies = [
    "used-lib>=1",
    "plugin-lib!=2", # Used by plugin loading.
]
[project.optional-dependencies]
extra = ["plugin-lib"]
[tool.example]
command = "plugin-lib"
example = '''
[project]
dependencies = ["fake"]
'''
"""
    config = tmp_path / "pyproject.toml"
    config.write_bytes(text.replace("\n", "\r\n").encode())
    request = ["--project", str(tmp_path)]
    assert main(["remove", "Plugin.Lib", *request, "--dry-run"]) == 0
    assert "plugin-lib!=2" in capsys.readouterr().out
    assert config.read_bytes() == text.replace("\n", "\r\n").encode()
    assert main(["remove", "Plugin.Lib", *request]) == 0
    assert main(["add", 'new-lib; python_version >= "3.12"', *request]) == 0
    updated = config.read_bytes()
    assert b"# Used by plugin loading.\r\n" in updated
    assert b"\n" not in updated.replace(b"\r\n", b"")
    assert (
        updated.split(b"[project.optional-dependencies]")[1]
        == text.replace("\n", "\r\n").encode().split(b"[project.optional-dependencies]")[1]
    )
    assert tomllib.loads(updated.decode())["project"]["dependencies"] == [
        "used-lib>=1",
        'new-lib; python_version >= "3.12"',
    ]


def test_inline_edits_and_optimistic_write(tmp_path):
    config = tmp_path / "pyproject.toml"
    config.write_text("[project]\nname='demo'\ndependencies=['a', 'b'] # keep\n")
    edit = plan_dependency_edit(tmp_path, remove=("b",))
    config.write_text(config.read_text() + "# concurrent change\n")
    with pytest.raises(ValueError, match="changed after"):
        edit.execute()
    assert plan_dependency_edit(tmp_path, remove=("b",)).execute()
    assert plan_dependency_edit(tmp_path, add=("c>=1",)).execute()
    assert config.read_text().endswith("# keep\n# concurrent change\n")
    assert tomllib.loads(config.read_text())["project"]["dependencies"] == ["a", "c>=1"]


def test_add_static_dependency_field_and_refuse_conflict(tmp_path):
    config = tmp_path / "pyproject.toml"
    config.write_text('[project] # preserve\nname = "demo"\n')
    assert plan_dependency_edit(tmp_path, add=("a",)).execute()
    assert config.read_text().startswith('[project] # preserve\ndependencies = ["a"]\n')
    with pytest.raises(ValueError, match="already declared"):
        plan_dependency_edit(tmp_path, add=("a>=1",))
