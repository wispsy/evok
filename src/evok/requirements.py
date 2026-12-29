"""Parse distribution requirements without loading resolver state."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from evok.markers import marker_applies, validate_marker
from evok.pep440 import SpecifierSet

_NAME = r"[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9])?"


def canonical_name(name: str, *, validate: bool = False) -> str:
    """Normalize a distribution name, optionally checking its spelling first."""
    if validate and not re.fullmatch(_NAME, name):
        raise ValueError(f"Invalid distribution name: {name!r}")
    return re.sub(r"[-_.]+", "-", name).lower()


def dependency_name(declaration: str) -> str | None:
    """Extract a normalized name from a declaration, including extras and references."""
    pattern = rf"\s*({_NAME})(?=\s|$|[\[(@;<>!=~])"
    match = re.match(pattern, declaration)
    return canonical_name(match[1]) if match else None


def split_marker(requirement: str) -> tuple[str, str | None]:
    """Separate an environment marker without splitting semicolons inside a URL."""
    if direct := re.match(r"[^;]*?@[ \t]*\S+", requirement):
        tail = requirement[direct.end() :].strip(" \t")
        if tail.startswith(";"):
            return requirement[: direct.end()].strip(" \t"), tail[1:].strip(" \t")
        return requirement.strip(" \t"), None
    value, separator, marker = requirement.partition(";")
    return value.strip(" \t"), marker.strip(" \t") if separator else None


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
        if any(char in req_str for char in "\r\n\f\v"):
            raise ValueError(f"Invalid requirement whitespace: {req_str!r}")
        req_clean, marker = split_marker(req_str)
        if marker is not None:
            validate_marker(marker)

        match = re.fullmatch(rf"({_NAME})[ \t]*(.*)", req_clean)
        if not match:
            raise ValueError(f"Invalid requirement string: {req_str!r}")

        name = canonical_name(match.group(1))
        spec_str = match.group(2).strip(" \t")
        extras = frozenset()
        if spec_str.startswith("["):
            text, end, spec_str = spec_str[1:].partition("]")
            names = [name.strip(" \t") for name in text.split(",")] if text.strip(" \t") else []
            if not end or any(not re.fullmatch(_NAME, name) for name in names):
                raise ValueError(f"Invalid requirement extras: {req_str!r}")
            extras = frozenset(map(canonical_name, names))
            spec_str = spec_str.strip(" \t")
        if spec_str.startswith("@"):
            url = spec_str[1:].strip(" \t")
            if not url or any(char.isspace() for char in url):
                raise ValueError(f"Invalid direct reference: {req_str!r}")
            return cls(name, marker=marker, raw=req_str, extras=extras, url=url)
        if spec_str.startswith("(") and spec_str.endswith(")"):
            spec_str = spec_str[1:-1].strip(" \t")
        if spec_str and any(not clause.strip(" \t") for clause in spec_str.removesuffix(",").split(",")):
            raise ValueError(f"Invalid requirement specifier: {req_str!r}")
        specifier = SpecifierSet(spec_str)
        if any(clause.op == "===" and not clause.target_str for clause in specifier.clauses):
            raise ValueError(f"Invalid arbitrary equality constraint: {req_str!r}")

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
