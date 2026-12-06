import pytest

from evok.cli import main
from evok.workspace import Workspace


def write_project(path, name, dependencies=(), *, workspace=None):
    path.mkdir(parents=True, exist_ok=True)
    config = path / "pyproject.toml"
    text = f'[project]\nname = "{name}"\nversion = "1.0"\ndependencies = {list(dependencies)!r}\n'
    if workspace is not None:
        text += f"\n[tool.evok.workspace]\nmembers = {list(workspace)!r}\n"
    config.write_text(text)
    package = path / "src" / name.lower().replace("-", "_").replace(".", "_")
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").touch()
    return config


def test_workspace_discovers_members_and_orders_active_edges(tmp_path, capsys):
    write_project(tmp_path, "app", ("local_lib>=1",), workspace=("packages/*",))
    lib = tmp_path / "packages/lib"
    write_project(lib, "local-lib", ('app; python_version < "2"',))
    unrelated = tmp_path / "unrelated"
    write_project(unrelated, "another")
    assert Workspace.discover(unrelated) is None

    workspace = Workspace.discover(lib / "src")
    assert workspace.root == tmp_path
    assert workspace.graph().order(("APP",)) == ("local-lib", "app")
    assert main(["workspace", "graph", str(lib)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "local-lib (packages/lib)",
        "app (.) -> local-lib",
    ]


def test_workspace_reports_cycles_conflicts_and_duplicate_names(tmp_path):
    write_project(tmp_path, "app", ("lib",), workspace=("packages/*",))
    lib = tmp_path / "packages/lib"
    write_project(lib, "lib", ("app",))
    with pytest.raises(ValueError, match="app -> lib -> app"):
        Workspace.discover(lib).graph().order()

    write_project(lib, "lib", ("app>=2",))
    with pytest.raises(ValueError, match="workspace provides app==1.0"):
        Workspace.discover(lib).graph()

    write_project(lib, "APP")
    with pytest.raises(ValueError, match="Duplicate workspace project name"):
        Workspace.discover(tmp_path)


def test_workspace_requires_members_to_stay_under_root(tmp_path):
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.evok.workspace]\nmembers = ["../outside"]\n')
    with pytest.raises(ValueError, match="Invalid workspace member path"):
        Workspace.discover(tmp_path)
