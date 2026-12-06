"""Read-only Python project models shared with the build backend."""

from pathlib import Path

from evok_build.project import BuildSystem, Project, ProjectMetadata

__all__ = ["BuildSystem", "Project", "ProjectMetadata", "find_project"]


def find_project(directory: Path) -> Project | None:
    """Find the closest ancestor that declares project metadata."""
    for root in (directory, *directory.parents):
        if (root / "pyproject.toml").is_file():
            project = Project.load(root)
            if "project" in project.config:
                return project
    return None
