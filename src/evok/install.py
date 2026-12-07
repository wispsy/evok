"""Plan and install project and workspace dependencies into isolated environments."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import venv
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from evok.dependency_groups import group_requirements, project_requirements
from evok.editable_lock import EditableBuildLock, editable_configuration
from evok.environment_integrity import snapshot, verify
from evok.index import (
    LocalWheelFile,
    LocalWheelSource,
    PyPIProvider,
    SourceWheelFile,
    WheelCandidate,
    WheelFile,
)
from evok.metadata import PyPISimpleClient
from evok.pep440 import BitPackedVersion
from evok.project import Project
from evok.project_env import ProjectEnvironments
from evok.project_files import project_mutex
from evok.resolver import Candidate, CandidateUnavailable, InMemoryProvider, Resolver
from evok.targets import ResolutionTarget, TargetContext
from evok.wheel_install import execute_wheel_install, plan_wheel_install
from evok.wheel_tags import WheelName
from evok.workspace import Workspace, declared_sources, workspace_builder


@dataclass(frozen=True)
class EditableProject:
    """A local project's portable path and install inputs for the lockfile."""

    name: str
    path: str
    sha256: str
    build: EditableBuildLock | None = None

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
    source_root: Path | None = None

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
        if workspace is None:
            if not isinstance(project, Project):
                project = Project.load(project)
            sources = declared_sources(project, {})
            _check_python(project, context)
            return cls(
                project, project_requirements(project, groups),
                index_only=frozenset(name for name, kind in sources.items() if kind == "index"),
                path_sources={name: source for name, source in sources.items()
                              if isinstance(source, LocalWheelSource)},
            )

        requirements = group_requirements(workspace.root_project, groups)
        if not workspace.root_is_package:
            _check_python(workspace.root_project, context)
            requirements = workspace.root_project.metadata.dependencies + requirements
        local = []
        local_names = workspace.local_names
        order = workspace.graph(applies=context.applies).order(tuple(local_names)) if local_names else ()
        recorded = (
            {editable.name: editable for editable in recorded_editables}
            if recorded_editables is not None else None
        )
        for name in order:
            member = workspace.projects[name]
            _check_python(member, context)
            if member.build_system.backend in (None, "evok_build.backend", "uv_build"):
                requirements += project_requirements(member)
                editable = EditableProject.inspect(name, workspace.root, member)
            else:
                path = member.root.relative_to(workspace.root).as_posix()
                configuration = editable_configuration(member)
                if recorded is None:
                    from evok.declared_build import build_locked_editable

                    if context.target != ResolutionTarget.current():
                        raise ValueError("Declared editable metadata must be resolved on the target interpreter")
                    _, _, build = build_locked_editable(member.root, index_url)
                    if editable_configuration(Project.load(member.root)) != configuration:
                        raise ValueError(f"Editable configuration changed during resolution: {name}")
                    editable = EditableProject(name, path, configuration, build)
                else:
                    editable = recorded.get(name)
                    if (
                        editable is None or editable.build is None
                        or editable.path != path or editable.sha256 != configuration
                    ):
                        raise ValueError(f"Declared editable lock is stale for {name}; run ev lock")
                needs_python = editable.build.requires_python
                if needs_python and not context.allows_python(needs_python):
                    raise ValueError(f"{name} editable metadata requires Python {needs_python}")
                requirements += editable.build.dependencies
            local.append((editable, member))
        return cls(
            workspace.root_project,
            requirements,
            tuple(local),
            frozenset(name for name, kind in workspace.sources.items() if kind == "index"),
            frozenset(workspace.projects) - workspace.sources.keys() - local_names,
            path_sources={name: source for name, source in workspace.sources.items()
                          if isinstance(source, LocalWheelSource)},
        )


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
            assert project.version is not None
            build = editable.build
            self.local.add_package(
                editable.name,
                project.version,
                list(build.dependencies) if build else None,
                optional_dependencies=(
                    {extra: () for extra in build.extras}
                    if build else project.metadata.optional_dependencies
                ),
            )

    def get_candidates(self, package_name: str) -> list[Candidate]:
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

    def get_direct_candidate(self, name: str, reference: str) -> Candidate:
        if name in self.inputs.path_sources:
            raise CandidateUnavailable(f"A direct wheel conflicts with the local source for {name}")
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
        if self.editables:
            inputs["editables"] = [
                (item.name, item.path, item.sha256) if item.build is None
                else (item.name, item.path, item.sha256, asdict(item.build))
                for item in self.editables
            ]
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
) -> InstallPlan:
    provider = PyPIProvider(
        index_url, context=context, locked_wheels=locked_wheels, allow_new_wheels=allow_new_wheels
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
        store._activate(_provision(plan, store))
    return plan.environment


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
        venv.EnvBuilder(symlinks=True).create(environment)
        records = []
        for wheel in plan.wheels:
            content = wheel.download(client)
            install = plan_wheel_install(
                environment, wheel.filename, content, origin=wheel.url if wheel.direct else None,
                origin_sha256=wheel.source.sha256 if wheel.direct and isinstance(wheel, SourceWheelFile) else None,
            )
            execute_wheel_install(install, content)
            records.append(install.record)
        for editable in plan.editables:
            project = Project.load(store.root / editable.path)
            if editable.build is not None:
                from evok.declared_build import build_locked_editable

                if editable_configuration(project) != editable.sha256:
                    raise ValueError(f"Editable configuration changed before installation: {editable.name}")
                filename, content, _ = build_locked_editable(project.root, plan.index_url, editable.build)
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
