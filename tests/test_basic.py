import tomllib
from pathlib import Path

import evok


def test_version() -> None:
    project_file = Path(__file__).resolve().parents[1] / "pyproject.toml"
    project = tomllib.loads(project_file.read_text(encoding="utf-8"))
    assert evok.__version__ == project["project"]["version"]
