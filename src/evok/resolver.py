"""Provider-driven dependency resolution with constraint satisfaction and backtracking."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, TypeAlias

from evok.markers import marker_applies
from evok.pep440 import BitPackedVersion, SpecifierSet


def canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def dependency_name(declaration: str) -> str | None:
    """Extract a normalized name from a declaration, including extras and references."""
    pattern = r"\s*([a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9])?)(?=\s|$|[\[(@;<>!=~])"
    match = re.match(pattern, declaration)
    return canonical_name(match[1]) if match else None


MarkerCheck: TypeAlias = Callable[[str, str], bool]


def _current_marker(marker: str, extra: str = "") -> bool:
    from evok.markers import marker_environment

    return marker_applies(marker, marker_environment() | {"extra": extra})


def split_marker(requirement: str) -> tuple[str, str | None]:
    """Separate an environment marker without splitting semicolons inside a URL."""
    if direct := re.match(r"[^;]*?@\s*\S+", requirement):
        tail = requirement[direct.end() :].strip()
        if tail.startswith(";"):
            return requirement[: direct.end()].strip(), tail[1:].strip()
        return requirement.strip(), None
    value, separator, marker = requirement.partition(";")
    return value.strip(), marker.strip() if separator else None


@dataclass(frozen=True)
class Requirement:
    """Dependency requirement (e.g. 'requests>=2.28.0,<3.0.0; python_version>=\"3.10\"')."""

    name: str
    specifier: SpecifierSet = field(default_factory=SpecifierSet)
    marker: str | None = None
    raw: str = ""
    extras: frozenset[str] = frozenset()
    url: str | None = None

    @classmethod
    def parse(cls, req_str: str) -> Requirement:
        req_clean, marker = split_marker(req_str)

        match = re.fullmatch(r"([a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9])?)\s*(.*)", req_clean)
        if not match:
            raise ValueError(f"Invalid requirement string: {req_str!r}")

        name = canonical_name(match.group(1))
        spec_str = match.group(2).strip()
        extras = frozenset()
        if spec_str.startswith("["):
            text, end, spec_str = spec_str[1:].partition("]")
            names = [name.strip() for name in text.split(",")] if text.strip() else []
            if not end or any(
                not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9])?", name)
                for name in names
            ):
                raise ValueError(f"Invalid requirement extras: {req_str!r}")
            extras = frozenset(map(canonical_name, names))
            spec_str = spec_str.strip()
        if spec_str.startswith("@"):
            url = spec_str[1:].strip()
            if not url or any(char.isspace() for char in url):
                raise ValueError(f"Invalid direct reference: {req_str!r}")
            return cls(name, marker=marker, raw=req_str, extras=extras, url=url)
        if spec_str.startswith("(") and spec_str.endswith(")"):
            spec_str = spec_str[1:-1].strip()
        if spec_str and any(
            not re.match(r"(?:~=|==|!=|<=|>=|<|>)\s*[^<>=!~]", clause.strip())
            for clause in spec_str.rstrip(",").split(",")
        ):
            raise ValueError(f"Unsupported requirement specifier: {req_str!r}")
        specifier = SpecifierSet(spec_str) if spec_str else SpecifierSet()

        return cls(name=name, specifier=specifier, marker=marker, raw=req_str, extras=extras)

    @classmethod
    def for_current_environment(
        cls, requirement: str, *, applies: Callable[[str], bool] = marker_applies
    ) -> Requirement | None:
        """Parse an active requirement, ignoring the syntax of inactive dependencies."""
        _, marker = split_marker(requirement)
        if marker is not None and not applies(marker):
            return None
        return cls.parse(requirement)

    def __str__(self) -> str:
        return self.raw or f"{self.name}{self.specifier.raw}"


@dataclass
class Candidate:
    """A specific version candidate for a package."""

    name: str
    version: BitPackedVersion
    dependencies: list[Requirement] = field(default_factory=list)
    direct_url: str | None = field(default=None, kw_only=True)
    provides_extras: frozenset[str] | None = field(default=None, kw_only=True)

    def requirements_for(self, extras: frozenset[str], applies: MarkerCheck) -> list[Requirement]:
        return [
            req
            for req in self.dependencies
            if req.marker is None
            or any(applies(req.marker, extra) for extra in ("", *sorted(extras)))
        ]

    def __str__(self) -> str:
        return f"{self.name}=={self.version}"

    def prepare(self) -> Candidate:
        """Load dependency metadata when the resolver considers this version."""
        return self


class PackageProvider(Protocol):
    """Protocol for candidate search."""

    def get_candidates(self, package_name: str) -> list[Candidate]:
        """Return available candidates for package_name sorted descending by version."""
        ...


class InMemoryProvider:
    """In-memory package repository provider for tests and custom graphs."""

    def __init__(self, data: dict[str, dict[str, list[str]]] | None = None) -> None:
        # data: {pkg_name: {version_str: [dep_str1, dep_str2]}}
        self._packages: dict[str, list[Candidate]] = {}
        if data:
            for pkg, versions in data.items():
                safe_name = canonical_name(pkg)
                cands: list[Candidate] = []
                for v_str, deps in versions.items():
                    reqs = [Requirement.parse(d) for d in deps]
                    cands.append(
                        Candidate(
                            name=safe_name,
                            version=BitPackedVersion(v_str),
                            dependencies=reqs,
                        )
                    )
                # Sort descending by version
                cands.sort(key=lambda c: c.version, reverse=True)
                self._packages[safe_name] = cands

    def add_package(
        self,
        name: str,
        version: str,
        dependencies: list[str] | None = None,
        *,
        optional_dependencies: Mapping[str, tuple[str, ...]] | None = None,
    ) -> None:
        safe_name = canonical_name(name)
        deps = [Requirement.parse(d) for d in dependencies or []]
        if optional_dependencies is not None:
            for group, declarations in optional_dependencies.items():
                for declaration in declarations:
                    value, marker = split_marker(declaration)
                    condition = f"extra == '{canonical_name(group)}'"
                    if marker is not None:
                        condition = f"({marker}) and {condition}"
                    deps.append(Requirement.parse(f"{value} ; {condition}"))
        provides = (
            frozenset(map(canonical_name, optional_dependencies))
            if optional_dependencies is not None
            else None
        )
        cand = Candidate(safe_name, BitPackedVersion(version), deps, provides_extras=provides)
        if safe_name not in self._packages:
            self._packages[safe_name] = []
        self._packages[safe_name].append(cand)
        self._packages[safe_name].sort(key=lambda c: c.version, reverse=True)

    def get_candidates(self, package_name: str) -> list[Candidate]:
        safe_name = canonical_name(package_name)
        return self._packages.get(safe_name, [])


@dataclass
class ResolutionGraph:
    """Resolved dependency graph."""

    packages: dict[str, Candidate] = field(default_factory=dict)
    selected_dependencies: dict[str, list[Requirement]] = field(default_factory=dict)

    def __contains__(self, name: str) -> bool:
        return canonical_name(name) in self.packages

    def get(self, name: str) -> Candidate | None:
        return self.packages.get(canonical_name(name))

    def to_lock_dict(self) -> dict[str, dict[str, str | list[str]]]:
        return {
            name: {
                "version": str(cand.version),
                "dependencies": [
                    str(d) for d in self.selected_dependencies.get(name, cand.dependencies)
                ],
            }
            for name, cand in sorted(self.packages.items())
        }


class ResolutionError(Exception):
    """Raised when dependency resolution fails due to unsatisfiable constraints."""


class CandidateUnavailable(ResolutionError):
    """A candidate cannot be used in this resolver's supported subset."""


def _constraint_text(requirement: Requirement) -> str:
    if requirement.url is not None:
        return f"{requirement.name} @ <direct wheel>"
    return str(requirement)


def _conflict_chains(name, roots, selected, dependencies) -> list[str]:
    chains = [_constraint_text(root) for root in roots if canonical_name(root.name) == name]
    queue = deque((canonical_name(root.name), ()) for root in roots)
    seen = set()
    while queue:
        parent, ancestry = queue.popleft()
        if parent in seen or parent not in selected:
            continue
        seen.add(parent)
        ancestry = (*ancestry, str(selected[parent]))
        for dependency in dependencies.get(parent, ()):
            child = canonical_name(dependency.name)
            if child == name:
                chains.append(" -> ".join((*ancestry, _constraint_text(dependency))))
            if child not in seen:
                queue.append((child, ancestry))
    return list(dict.fromkeys(chains))


class Resolver:
    """Resolve requirements against a provider, backtracking on conflicts."""

    def __init__(
        self, provider: PackageProvider | None = None, *, applies: MarkerCheck = _current_marker
    ) -> None:
        self.provider = provider or InMemoryProvider()
        self.applies = applies

    def resolve(self, root_requirements: list[str | Requirement]) -> ResolutionGraph:
        roots = []
        for root in root_requirements:
            if isinstance(root, str):
                parsed = Requirement.for_current_environment(root, applies=self.applies)
            else:
                parsed = root if root.marker is None or self.applies(root.marker, "") else None
            if parsed is not None:
                roots.append(parsed)

        failures: dict[str, str] = {}
        result = self._search(roots, {}, failures, set())
        if result is None:
            details = "\n".join(failures.values())
            raise ResolutionError(f"Could not resolve dependencies:\n{details}")
        return result

    def _search(self, roots, selected, failures, visited) -> ResolutionGraph | None:
        constraints = {}
        dependencies = {}
        expanded = {}
        invalid = {}

        def record(name, reason):
            chains = _conflict_chains(name, roots, selected, dependencies)
            details = "".join(f"\n  - {chain}" for chain in chains)
            failures[name] = f"{name}: {reason}{details}"

        for root in roots:
            constraints.setdefault(canonical_name(root.name), []).append(root)

        # A later dependency may request another extra on an already selected package.
        # Expand again until the requested extras and reachable dependencies stabilize.
        while True:
            changed = False
            for name in list(constraints):
                candidate = selected.get(name)
                if candidate is None:
                    continue
                extras = frozenset(extra for req in constraints[name] for extra in req.extras)
                if expanded.get(name) == extras:
                    continue
                if candidate.provides_extras is not None and (
                    missing := extras - candidate.provides_extras
                ):
                    invalid[name] = (
                        f"{candidate} does not provide extra(s): {', '.join(sorted(missing))}"
                    )
                    active = []
                else:
                    try:
                        active = candidate.requirements_for(extras, self.applies)
                    except CandidateUnavailable as error:
                        invalid[name] = str(error)
                        active = []
                for req in active:
                    pending = constraints.setdefault(canonical_name(req.name), [])
                    if req not in pending:
                        pending.append(req)
                dependencies[name] = active
                expanded[name] = extras
                changed = True
            if not changed:
                break

        selected = {name: candidate for name, candidate in selected.items() if name in constraints}
        key = tuple(sorted((name, id(candidate)) for name, candidate in selected.items()))
        if key in visited:
            return None
        visited.add(key)
        try:
            return self._choose(
                roots, selected, constraints, dependencies, invalid, failures, record, visited
            )
        finally:
            visited.remove(key)

    def _choose(
        self, roots, selected, constraints, dependencies, invalid, failures, record, visited
    ):
        for name, candidate in selected.items():
            requirements = constraints[name]
            urls = {req.url for req in requirements if req.url is not None}
            if urls and urls != {candidate.direct_url}:
                if len(urls) == 1:
                    return self._try_candidates(
                        name, roots, selected, requirements, failures, record, visited
                    )
                record(name, "conflicting direct wheel references")
                return None
            if (candidate.direct_url and not urls) or not all(
                req.specifier.contains(candidate.version) for req in requirements
            ):
                record(name, f"selected {candidate} conflicts with the active requirements")
                return None

        pending = [name for name in constraints if name not in selected]
        if not pending:
            for name, reason in invalid.items():
                record(name, reason)
            return None if invalid else ResolutionGraph(selected, dependencies)
        # A package that is absent from the index may still be supplied by a
        # direct reference declared in another pending package's metadata.
        for name in pending:
            candidates = self._candidates(name, constraints[name], record)
            if candidates:
                return self._try_candidates(
                    name, roots, selected, constraints[name], failures, record, visited, candidates
                )
        for name, reason in invalid.items():
            record(name, reason)
        return None

    def _candidates(self, name, requirements, record):
        urls = {req.url for req in requirements if req.url is not None}
        if urls:
            if len(urls) != 1:
                record(name, "conflicting direct wheel references")
                return []
            direct = getattr(self.provider, "get_direct_candidate", None)
            try:
                candidate = direct(name, next(iter(urls))) if direct is not None else None
            except CandidateUnavailable as error:
                record(name, str(error))
                return []
            if candidate is None:
                record(name, "no supported direct wheel")
                return []
            candidates = [candidate]
        else:
            try:
                candidates = self.provider.get_candidates(name)
            except CandidateUnavailable as error:
                record(name, str(error))
                return []
        candidates = [
            candidate
            for candidate in candidates
            if all(req.specifier.contains(candidate.version) for req in requirements)
        ]
        if not candidates:
            requested = ", ".join(map(_constraint_text, requirements))
            record(name, f"no matching candidate for {requested}")
        return candidates

    def _try_candidates(
        self, name, roots, selected, requirements, failures, record, visited, candidates=None
    ):
        if candidates is None:
            candidates = self._candidates(name, requirements, record)
        for candidate in candidates:
            try:
                candidate = candidate.prepare()
            except CandidateUnavailable as error:
                record(name, str(error))
                continue
            result = self._search(roots, selected | {name: candidate}, failures, visited)
            if result is not None:
                return result
        return None
