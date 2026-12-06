"""Provider-driven dependency resolution with constraint satisfaction and backtracking."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from evok.markers import marker_applies
from evok.pep440 import BitPackedVersion, SpecifierSet


def canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def dependency_name(declaration: str) -> str | None:
    """Extract a normalized name from a declaration, including extras and references."""
    pattern = r"\s*([a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9])?)(?=\s|$|[\[(@;<>!=~])"
    match = re.match(pattern, declaration)
    return canonical_name(match[1]) if match else None


@dataclass(frozen=True)
class Requirement:
    """Dependency requirement (e.g. 'requests>=2.28.0,<3.0.0; python_version>=\"3.10\"')."""

    name: str
    specifier: SpecifierSet = field(default_factory=SpecifierSet)
    marker: str | None = None
    raw: str = ""

    @classmethod
    def parse(cls, req_str: str) -> Requirement:
        req_clean = req_str.strip()
        marker = None
        if ";" in req_clean:
            req_clean, marker = (part.strip() for part in req_clean.split(";", 1))

        match = re.fullmatch(r"([a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9])?)\s*(.*)", req_clean)
        if not match:
            raise ValueError(f"Invalid requirement string: {req_str!r}")

        name = canonical_name(match.group(1))
        spec_str = match.group(2).strip()
        if spec_str.startswith(("[", "@")):
            raise ValueError(f"Extras and direct references are unsupported: {req_str!r}")
        if spec_str.startswith("(") and spec_str.endswith(")"):
            spec_str = spec_str[1:-1].strip()
        if spec_str and any(
            not re.match(r"(?:~=|==|!=|<=|>=|<|>)\s*[^<>=!~]", clause.strip())
            for clause in spec_str.rstrip(",").split(",")
        ):
            raise ValueError(f"Unsupported requirement specifier: {req_str!r}")
        specifier = SpecifierSet(spec_str) if spec_str else SpecifierSet()

        return cls(name=name, specifier=specifier, marker=marker, raw=req_str)

    @classmethod
    def for_current_environment(
        cls, requirement: str, *, applies: Callable[[str], bool] = marker_applies
    ) -> Requirement | None:
        """Parse an active requirement, ignoring the syntax of inactive dependencies."""
        _, separator, marker = requirement.partition(";")
        if separator and not applies(marker):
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

    def add_package(self, name: str, version: str, dependencies: list[str] | None = None) -> None:
        safe_name = canonical_name(name)
        deps = [Requirement.parse(d) for d in dependencies or []]
        cand = Candidate(name=safe_name, version=BitPackedVersion(version), dependencies=deps)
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

    def __contains__(self, name: str) -> bool:
        return canonical_name(name) in self.packages

    def get(self, name: str) -> Candidate | None:
        return self.packages.get(canonical_name(name))

    def to_lock_dict(self) -> dict[str, dict[str, str | list[str]]]:
        return {
            name: {
                "version": str(cand.version),
                "dependencies": [str(d) for d in cand.dependencies],
            }
            for name, cand in sorted(self.packages.items())
        }


class ResolutionError(Exception):
    """Raised when dependency resolution fails due to unsatisfiable constraints."""


class CandidateUnavailable(ResolutionError):
    """A candidate cannot be used in this resolver's supported subset."""


class Resolver:
    """PubGrub-inspired backtracking dependency resolver."""

    def __init__(
        self,
        provider: PackageProvider | None = None,
        *,
        applies: Callable[[str], bool] = marker_applies,
    ) -> None:
        self.provider = provider or InMemoryProvider()
        self.applies = applies

    def resolve(self, root_requirements: list[str | Requirement]) -> ResolutionGraph:
        """Resolve a list of root requirements into a consistent ResolutionGraph."""
        # Evaluate conditional requirements before parsing optional extras or URLs.
        constraints: dict[str, list[Requirement]] = {}
        for root in root_requirements:
            if isinstance(root, str):
                req = Requirement.for_current_environment(root, applies=self.applies)
            else:
                req = root if root.marker is None or self.applies(root.marker) else None
            if req is None:
                continue
            constraints.setdefault(canonical_name(req.name), []).append(req)

        resolved: dict[str, Candidate] = {}
        failures: dict[str, str] = {}
        success = self._backtrack(list(constraints), constraints, resolved, failures)
        if not success:
            details = "; ".join(failures.values())
            raise ResolutionError(
                f"Could not resolve dependencies for {root_requirements}: {details}"
            )

        return ResolutionGraph(packages=resolved)

    def _backtrack(
        self,
        queue: list[str],
        constraints: dict[str, list[Requirement]],
        resolved: dict[str, Candidate],
        failures: dict[str, str],
    ) -> bool:
        if not queue:
            return True

        current_pkg = queue[0]
        remaining_queue = queue[1:]

        # Filter candidates matching all constraints for current_pkg
        active_constraints = constraints.get(current_pkg, [])
        all_candidates = self.provider.get_candidates(current_pkg)
        matching_candidates = [
            c
            for c in all_candidates
            if all(req.specifier.contains(c.version) for req in active_constraints)
        ]

        if not matching_candidates:
            requirements = ", ".join(str(req) for req in active_constraints)
            failures.setdefault(current_pkg, f"no matching candidate for {requirements}")
            return False

        for candidate in matching_candidates:
            try:
                candidate = candidate.prepare()
            except CandidateUnavailable as error:
                failures.setdefault(current_pkg, str(error))
                continue
            # Speculatively assign candidate
            resolved[current_pkg] = candidate

            # Add candidate's dependencies to constraints
            new_constraints: dict[str, list[Requirement]] = {
                k: list(v) for k, v in constraints.items()
            }
            new_queue = list(remaining_queue)
            conflict = False

            for dep in candidate.dependencies:
                if dep.marker is not None and not self.applies(dep.marker):
                    continue
                dep_name = canonical_name(dep.name)
                new_constraints.setdefault(dep_name, []).append(dep)

                # Check if already resolved package satisfies this new constraint
                if dep_name in resolved:
                    if not dep.specifier.contains(resolved[dep_name].version):
                        failures.setdefault(dep_name, f"{candidate} requires {dep}")
                        conflict = True
                        break
                elif dep_name not in new_queue:
                    new_queue.append(dep_name)

            if not conflict and self._backtrack(new_queue, new_constraints, resolved, failures):
                return True

            # Backtrack
            del resolved[current_pkg]

        return False
