"""Plan and install project and workspace dependencies into isolated environments."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import venv
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from evok.dependency_groups import group_requirements, project_requirements
from evok.editable_lock import EditableBuildLock, editable_configuration
from evok.environment_integrity import snapshot, verify
from evok.git_source import GitBuildSource
from evok.index import (
    DirectoryBuildSource,
    LocalDirectorySource,
    LocalWheelFile,
    LocalWheelSource,
    PyPIProvider,
    SdistFile,
    SourceWheelFile,
    WheelCandidate,
    WheelFile,
)
from evok.metadata import PyPISimpleClient
from evok.pep440 import BitPackedVersion
from evok.project import Project
from evok.project_env import ProjectEnvironments
from evok.project_files import project_mutex
from evok.resolver import (
    Candidate,
    CandidateUnavailable,
    InMemoryProvider,
    Resolver,
    canonical_name,
)
from evok.targets import ResolutionTarget, TargetContext
from evok.wheel_install import execute_wheel_install, plan_wheel_install
from evok.wheel_tags import WheelName
from evok.workspace import (
    NamedIndexSource,
    SourceClaim,
    Workspace,
    declared_indexes,
    declared_sources,
    workspace_builder,
)


@dataclass(frozen=True)
class EditableProject:
    """A local project's portable path and install inputs for the lockfile."""

    name: str
    path: str
    sha256: str
    build: EditableBuildLock | None = None
    version: str | None = None
    resolved_root: Path | None = field(default=None, compare=False, repr=False)

    @classmethod
    def inspect(cls, name: str, root: Path, project: Project) -> EditableProject:
        relative = project.root.relative_to(root)
        builder = workspace_builder(project)
        paths = {entry.path for entry in builder.plan("editable").files}
        paths.add(Path("pyproject.toml"))
        readme = project.config["project"].get("readme")
        if isinstance(readme, Mapping):
            readme = readme.get("file")
        if readme is not None:
            paths.add(Path(readme))
        files = []
        for path in sorted(paths):
            source = project.root / path
            files.append(
                (
                    path.as_posix(),
                    source.stat().st_mode & 0o111,
                    hashlib.sha256(source.read_bytes()).hexdigest(),
                )
            )
        digest = hashlib.sha256(json.dumps(files).encode()).hexdigest()
        return cls(name, relative.as_posix(), digest)


@dataclass(frozen=True)
class InstallInputs:
    project: Project
    requirements: tuple[str, ...]
    locals: tuple[tuple[EditableProject, Project], ...] = ()
    index_only: frozenset[str] = frozenset()
    unclaimed_members: frozenset[str] = frozenset()
    workspace_build_sources: frozenset[str] = frozenset()
    path_sources: Mapping[str, LocalWheelSource] = field(default_factory=dict)
    directory_sources: Mapping[str, LocalDirectorySource] = field(default_factory=dict)
    source_root: Path | None = None
    indexes: Mapping[str, str] = field(default_factory=dict)
    index_sources: Mapping[str, str] = field(default_factory=dict)

    @property
    def editables(self) -> tuple[EditableProject, ...]:
        return tuple(editable for editable, _ in self.locals)

    @classmethod
    def load(
        cls, project: Project | Path | str, groups: tuple[str, ...], context: TargetContext,
        *, index_url: str = "https://pypi.org/simple/",
        recorded_editables: tuple[EditableProject, ...] | None = None,
    ) -> InstallInputs:
        workspace = Workspace.discover(project.root if isinstance(project, Project) else project)
        recorded = (
            {editable.name: editable for editable in recorded_editables}
            if recorded_editables is not None else None
        )
        if workspace is None:
            if not isinstance(project, Project):
                project = Project.load(project)
            sources = declared_sources(project, {})
            _check_python(project, context)
            local = _directory_editables(project.root, sources, context, index_url, recorded)
            return cls(
                project, project_requirements(project, groups) + _editable_requirements(local),
                local,
                index_only=_index_only(sources),
                path_sources={name: source for name, source in sources.items()
                              if isinstance(source, LocalWheelSource)},
                directory_sources=_directory_sources(sources),
                indexes=declared_indexes(project),
                index_sources=_index_sources(sources),
            )

        requirements = group_requirements(workspace.root_project, groups)
        if not workspace.root_is_package:
            _check_python(workspace.root_project, context)
            requirements = workspace.root_project.metadata.dependencies + requirements
        local = []
        local_names = workspace.local_names
        order = workspace.graph(applies=context.applies).order(tuple(local_names)) if local_names else ()
        for name in order:
            member = workspace.projects[name]
            _check_python(member, context)
            if member.build_system.backend in (None, "evok_build.backend", "uv_build"):
                requirements += project_requirements(member)
                editable = EditableProject.inspect(name, workspace.root, member)
            else:
                path = member.root.relative_to(workspace.root).as_posix()
                editable = _declared_editable(name, path, member, context, index_url, recorded)
                assert editable.build is not None
                requirements += editable.build.dependencies
            local.append((editable, member))
        external = _directory_editables(workspace.root, workspace.sources, context, index_url, recorded)
        return cls(
            workspace.root_project,
            requirements + _editable_requirements(external),
            (*local, *external),
            _index_only(workspace.sources),
            frozenset(workspace.projects) - workspace.sources.keys() - local_names,
            path_sources={name: source for name, source in workspace.sources.items()
                          if isinstance(source, LocalWheelSource)},
            directory_sources=_directory_sources(workspace.sources),
            indexes=declared_indexes(workspace.root_project),
            index_sources=_index_sources(workspace.sources),
        )


def _index_only(sources: Mapping[str, SourceClaim]) -> frozenset[str]:
    return frozenset(
        name for name, source in sources.items()
        if source == "index" or isinstance(source, NamedIndexSource)
    )


def _index_sources(sources: Mapping[str, SourceClaim]) -> dict[str, str]:
    return {
        name: source.name for name, source in sources.items() if isinstance(source, NamedIndexSource)
    }


def _directory_sources(sources: Mapping[str, SourceClaim]) -> dict[str, LocalDirectorySource]:
    return {name: source for name, source in sources.items()
            if isinstance(source, LocalDirectorySource) and not source.editable}


def _editable_requirements(local: tuple[tuple[EditableProject, Project], ...]) -> tuple[str, ...]:
    return tuple(requirement for editable, _ in local if editable.build is not None
                 for requirement in editable.build.dependencies)


def _directory_editables(
    root: Path, sources: Mapping[str, str | LocalWheelSource | LocalDirectorySource],
    context: TargetContext, index_url: str,
    recorded: dict[str, EditableProject] | None,
) -> tuple[tuple[EditableProject, Project], ...]:
    local = []
    for name, source in sorted(sources.items()):
        if isinstance(source, LocalDirectorySource) and source.editable:
            project = Project.load(source.locate(root, name))
            if not project.name or canonical_name(project.name) != name:
                raise ValueError(f"Local editable metadata does not identify {name}")
            _check_python(project, context)
            editable = _declared_editable(
                name, source.path, project, context, index_url, recorded, external=True,
            )
            local.append((editable, project))
    return tuple(local)


def _declared_editable(
    name: str, path: str, project: Project, context: TargetContext, index_url: str,
    recorded: dict[str, EditableProject] | None, *, external: bool = False,
) -> EditableProject:
    configuration = editable_configuration(project)
    if recorded is None:
        from evok.declared_build import build_locked_editable

        if context.target != ResolutionTarget.current():
            raise ValueError("Declared editable metadata must be resolved on the target interpreter")
        filename, _, build = build_locked_editable(project.root, index_url)
        wheel = WheelName.parse(filename)
        assert wheel is not None
        if editable_configuration(Project.load(project.root)) != configuration:
            raise ValueError(f"Editable configuration changed during resolution: {name}")
        editable = EditableProject(name, path, configuration, build, wheel.version if external else None)
    else:
        selected = recorded.get(name)
        if (
            selected is None or selected.build is None or selected.path != path
            or selected.sha256 != configuration or external != (selected.version is not None)
        ):
            raise ValueError(f"Declared editable lock is stale for {name}; run ev lock")
        editable = selected
    assert editable.build is not None
    needs_python = editable.build.requires_python
    if needs_python and not context.allows_python(needs_python):
        raise ValueError(f"{name} editable metadata requires Python {needs_python}")
    return replace(editable, resolved_root=project.root) if external else editable


class _LocalProvider:
    def __init__(
        self,
        index: PyPIProvider,
        inputs: InstallInputs,
        build_candidate: Callable[[str], WheelCandidate] | None,
    ):
        self.index = index
        self.local = InMemoryProvider()
        self.inputs = inputs
        self.build_candidate = build_candidate
        self.names = {editable.name for editable, _ in inputs.locals}
        for editable, project in inputs.locals:
            version = editable.version or project.version
            assert version is not None
            build = editable.build
            self.local.add_package(
                editable.name,
                version,
                list(build.dependencies) if build else None,
                optional_dependencies=(
                    {extra: () for extra in build.extras}
                    if build else project.metadata.optional_dependencies
                ),
            )

    def get_candidates(self, package_name: str) -> list[Candidate]:
        directory = self.inputs.directory_sources.get(package_name)
        if directory is not None:
            return [self._directory_candidate(package_name, directory)]
        source = self.inputs.path_sources.get(package_name)
        if source is not None:
            wheel_name = WheelName.parse(source.filename)
            assert wheel_name is not None
            if self.index.host.preference(wheel_name.tags) is None:
                raise CandidateUnavailable(f"Local wheel is incompatible with the target: {source.filename}")
            wheel = LocalWheelFile.select(
                source, self.inputs.source_root or self.inputs.project.root, package_name
            )
            locked = self.index.locked_wheel(package_name)
            if locked is not None:
                if not isinstance(locked, LocalWheelFile) or locked.source != source:
                    raise CandidateUnavailable(f"Local wheel differs from the snapshot for {package_name}")
                wheel = replace(wheel, metadata_sha256=locked.metadata_sha256)
            elif self.index.requires_locked_wheels:
                raise CandidateUnavailable(f"Local wheel is absent from the snapshot for {package_name}")
            return [WheelCandidate(
                package_name, BitPackedVersion(wheel_name.version), wheel=wheel,
                _client=self.index.client, _context=self.index.context,
            )]
        if package_name in self.names:
            return self.local.get_candidates(package_name)
        if package_name in self.inputs.workspace_build_sources:
            assert self.build_candidate is not None
            return [self.build_candidate(package_name)]
        if package_name in self.inputs.unclaimed_members:
            raise CandidateUnavailable(
                f"Declare workspace = true or index = true for matching member {package_name}"
            )
        return self.index.get_candidates(package_name)

    def _directory_candidate(self, name: str, source: LocalDirectorySource) -> WheelCandidate:
        from evok.source_build import prepare_directory, verify_directory

        root = self.inputs.source_root or self.inputs.project.root
        locked = self.index.locked_wheel(name)
        if locked is not None:
            if (
                not isinstance(locked, SourceWheelFile)
                or not isinstance(locked.source, DirectoryBuildSource)
                or locked.source.path != source.path
            ):
                raise CandidateUnavailable(f"Local directory differs from the snapshot for {name}")
            wheel = verify_directory(locked, source, root, name)
        elif self.index.requires_locked_wheels:
            raise CandidateUnavailable(f"Local directory is absent from the snapshot for {name}")
        else:
            if self.index.context.target != ResolutionTarget.current():
                raise CandidateUnavailable("Local project builds must run on the target interpreter")
            wheel = prepare_directory(source.locate(root, name), source.path, name, self.index.client)
        filename = WheelName.parse(wheel.filename)
        if filename is None or self.index.host.preference(filename.tags) is None:
            raise CandidateUnavailable(f"Local project generated an incompatible wheel: {wheel.filename}")
        return WheelCandidate(
            name, BitPackedVersion(filename.version), wheel=wheel,
            _client=self.index.client, _context=self.index.context,
        )

    def get_direct_candidate(self, name: str, reference: str) -> Candidate:
        if name in self.inputs.path_sources or name in self.inputs.directory_sources:
            raise CandidateUnavailable(f"A direct requirement conflicts with the local source for {name}")
        if name in self.names or name in self.inputs.workspace_build_sources:
            raise CandidateUnavailable(f"A direct wheel conflicts with workspace member {name}")
        if name in self.inputs.index_only:
            raise CandidateUnavailable(f"A direct wheel conflicts with the index source for {name}")
        return self.index.get_direct_candidate(name, reference)


@dataclass(frozen=True)
class InstallPlan:
    """An inspectable selection of exact artifacts for the current interpreter."""

    project_root: Path
    index_url: str
    python: Path
    wheels: tuple[WheelFile, ...]
    editables: tuple[EditableProject, ...] = ()

    @property
    def environment(self) -> Path:
        return self.project_root / ".evok" / "venv"

    @property
    def identity(self) -> str:
        """Identify the environment inputs independently of transient download URLs."""
        python = self.python.resolve()
        inputs = {
            "layout": 2,
            "project": str(self.project_root.resolve()),
            "python": [str(python), sys.version, python.stat().st_mtime_ns],
            "wheels": sorted(
                (wheel.filename, wheel.sha256, wheel.metadata_sha256 or "") for wheel in self.wheels
            ),
        }
        direct = sorted((wheel.filename, wheel.url) for wheel in self.wheels if wheel.direct)
        if direct:
            inputs["direct"] = direct
        direct_archives = sorted(
            (wheel.filename, wheel.source.sha256)
            for wheel in self.wheels
            if wheel.direct and isinstance(wheel, SourceWheelFile) and isinstance(wheel.source, SdistFile)
        )
        if direct_archives:
            inputs["direct_archives"] = direct_archives
        git_sources = sorted(
            (wheel.filename, wheel.source.commit, wheel.source.sha256)
            for wheel in self.wheels
            if isinstance(wheel, SourceWheelFile) and isinstance(wheel.source, GitBuildSource)
        )
        if git_sources:
            inputs["git_sources"] = git_sources
        if self.editables:
            inputs["editables"] = [
                (item.name, item.path, item.sha256) if item.build is None
                else (item.name, item.path, item.sha256, item.build.record())
                for item in self.editables
            ]
        external_roots = [(item.name, str(item.resolved_root))
                          for item in self.editables if item.resolved_root is not None]
        if external_roots:
            inputs["editable_roots"] = external_roots
        return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def plan_install(
    project: Project | Path | str = ".",
    *,
    index_url: str = "https://pypi.org/simple/",
    groups: tuple[str, ...] = (),
) -> InstallPlan:
    """Resolve a project's static dependencies without writing to the project."""
    context = TargetContext(ResolutionTarget.current())
    return _resolve_install(
        InstallInputs.load(project, groups, context, index_url=index_url), index_url, context
    )


def _check_python(project: Project, context: TargetContext) -> None:
    requires_python = project.metadata.requires_python
    if requires_python and not context.allows_python(requires_python):
        raise ValueError(f"{project.name or 'Project'} requires Python {requires_python}")


def _resolve_install(
    inputs: InstallInputs,
    index_url: str,
    context: TargetContext,
    locked_wheels: tuple[WheelFile, ...] | None = None,
    *,
    allow_new_wheels: bool = False,
    build_candidate: Callable[[str], WheelCandidate] | None = None,
    wheels_only: bool = False,
) -> InstallPlan:
    provider = PyPIProvider(
        index_url, context=context, locked_wheels=locked_wheels, allow_new_wheels=allow_new_wheels,
        indexes=inputs.indexes, index_sources=inputs.index_sources, wheels_only=wheels_only,
    )
    graph = Resolver(_LocalProvider(provider, inputs, build_candidate), applies=context.applies).resolve(
        list(inputs.requirements)
    )
    local_names = {editable.name for editable in inputs.editables}
    wheels = []
    for name, candidate in sorted(graph.packages.items()):
        if name in local_names:
            continue
        if not isinstance(candidate, WheelCandidate):
            raise TypeError(f"No wheel selected for {candidate}")
        wheels.append(candidate.wheel)
    return InstallPlan(
        inputs.project.root,
        provider.client.index_url,
        Path(sys.executable),
        tuple(wheels),
        inputs.editables,
    )


def execute_install(plan: InstallPlan) -> Path:
    """Reuse a completed environment or install the verified wheels offline."""
    store = ProjectEnvironments(plan.project_root)
    with project_mutex(store.root):
        environment = store._activate(_provision(plan, store))
    return environment if os.name == "nt" else plan.environment


def _provision(plan: InstallPlan, store: ProjectEnvironments) -> Path:
    if plan.python != Path(sys.executable):
        raise ValueError("Use the interpreter that created this install plan")
    store.active()
    identity = plan.identity
    for environment in store.installed():
        if environment.identity == identity and verify(
            environment.path, environment.integrity, require_layout=True
        ):
            return environment.path

    state = store.state
    client = PyPISimpleClient(plan.index_url)
    state.mkdir(exist_ok=True)
    try:
        with (state / ".gitignore").open("x", encoding="utf-8") as ignore:
            ignore.write("*\n")
    except FileExistsError:
        pass
    environment = Path(tempfile.mkdtemp(prefix="env-", dir=state))
    try:
        venv.EnvBuilder(symlinks=os.name != "nt").create(environment)
        records = []
        for wheel in plan.wheels:
            wheel_client = PyPISimpleClient(wheel.index_url) if wheel.index_url else client
            content = wheel.download(wheel_client)
            source = wheel.source if isinstance(wheel, SourceWheelFile) else None
            directory = isinstance(source, DirectoryBuildSource)
            install = plan_wheel_install(
                environment, wheel.filename, content, origin=wheel.url if wheel.direct else None,
                origin_sha256=source.sha256 if wheel.direct and isinstance(source, SdistFile) else None,
                directory_origin=directory,
                git_commit=source.commit if isinstance(source, GitBuildSource) else None,
            )
            execute_wheel_install(install, content)
            records.append(install.record)
        for editable in plan.editables:
            project = Project.load(editable.resolved_root or store.root / editable.path)
            if editable.build is not None:
                from evok.declared_build import build_locked_editable

                if editable_configuration(project) != editable.sha256:
                    raise ValueError(f"Editable configuration changed before installation: {editable.name}")
                filename, content, _ = build_locked_editable(project.root, plan.index_url, editable.build)
                if editable.version is not None:
                    wheel_name = WheelName.parse(filename)
                    if wheel_name is None or BitPackedVersion(wheel_name.version) != BitPackedVersion(editable.version):
                        raise ValueError(f"Editable metadata version differs from the lock for {editable.name}")
                if editable_configuration(Project.load(project.root)) != editable.sha256:
                    raise ValueError(f"Editable configuration changed during installation: {editable.name}")
                install = plan_wheel_install(
                    environment, filename, content, editable_root=project.root
                )
                execute_wheel_install(install, content)
                records.append(install.record)
                continue
            if EditableProject.inspect(editable.name, store.root, project) != editable:
                raise ValueError(f"Editable project changed before installation: {editable.name}")
            builder = workspace_builder(project)
            with tempfile.TemporaryDirectory(prefix="evok-editable-") as directory:
                artifact = builder.execute(builder.plan("editable"), directory)
                content = artifact.path.read_bytes()
            current = EditableProject.inspect(editable.name, store.root, Project.load(project.root))
            if current != editable:
                raise ValueError(f"Editable project changed during installation: {editable.name}")
            install = plan_wheel_install(environment, artifact.path.name, content)
            execute_wheel_install(install, content)
            records.append(install.record)
        store._complete(environment, identity, snapshot(environment, records))
        return environment
    except BaseException:
        shutil.rmtree(environment)
        raise
