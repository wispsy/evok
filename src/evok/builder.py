"""Pure-Python standard wheel/sdist builder and standalone zipapp bundler.

Implements:
- PEP 427 standard wheel packaging
- PEP 625 / PEP 517 standard source distribution (sdist .tar.gz)
- Single-file zero-binary zipapp (.pyz) executable creation
"""

from __future__ import annotations

import shutil
import tempfile
import zipapp
from dataclasses import replace
from pathlib import Path

from evok_build import BuildArtifact, Builder, BuildPlan

from evok.project import Project
from evok.workspace import Workspace, workspace_builder


def load_project_metadata(project_dir: Path | str) -> dict[str, str | list[str]]:
    """Parse pyproject.toml and return normalized project metadata."""
    metadata = Project.load(project_dir).metadata
    if not metadata.name:
        raise ValueError("Missing 'project.name' in pyproject.toml")

    return {
        "name": metadata.name,
        "version": metadata.version if metadata.version is not None else "0.1.0",
        "description": metadata.description or "",
        "requires_python": (
            metadata.requires_python if metadata.requires_python is not None else ">=3.12"
        ),
        "dependencies": list(metadata.dependencies),
    }


def build_wheel(project_dir: Path | str, dist_dir: Path | str | None = None) -> Path:
    """Build a pure-Python wheel from project_dir."""
    builder = Builder(project_dir)
    return builder.execute(builder.plan("wheel"), dist_dir).path


def build_sdist(project_dir: Path | str, dist_dir: Path | str | None = None) -> Path:
    """Build a source distribution from project_dir."""
    builder = Builder(project_dir)
    return builder.execute(builder.plan("sdist"), dist_dir).path


def plan_workspace_build(
    workspace: Workspace, packages: tuple[str, ...] = ()
) -> tuple[tuple[Builder, BuildPlan], ...]:
    """Plan pure-Python distribution pairs in workspace dependency order."""
    graph = workspace.graph(include_build=True)
    plans = []
    for name in graph.order(packages):
        builder = workspace_builder(workspace.projects[name])
        plans.extend((builder, builder.plan(target)) for target in ("wheel", "sdist"))
    return tuple(plans)


def execute_workspace_build(
    plans: tuple[tuple[Builder, BuildPlan], ...], dist: Path
) -> tuple[BuildArtifact, ...]:
    """Publish artifacts to the output directory after all builds succeed."""
    with tempfile.TemporaryDirectory(prefix="evok-build-") as staging:
        artifacts = [builder.execute(plan, staging) for builder, plan in plans]
        dist.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".evok-build-", dir=dist) as landing:
            paths = [Path(shutil.copy2(artifact.path, landing)) for artifact in artifacts]
            return tuple(
                replace(artifact, path=path.replace(dist / path.name))
                for artifact, path in zip(artifacts, paths, strict=True)
            )


def build_zipapp(
    source_dir: Path | str,
    output_path: Path | str,
    main_entrypoint: str = "evok.cli:main",
) -> Path:
    """Package a Python package source tree into an executable standalone .pyz zipapp."""
    src = Path(source_dir).resolve()
    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    has_main = (src / "__main__.py").is_file()
    entry = None if has_main else main_entrypoint

    zipapp.create_archive(
        src,
        target=out,
        interpreter="/usr/bin/env python3",
        main=entry,
        compressed=True,
    )
    # Ensure executable permission
    out.chmod(0o755)
    return out
