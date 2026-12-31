"""Evok: Pure-Python high-performance package manager and virtualization runtime."""

from importlib import import_module

from evok.pep440 import BitPackedVersion, SpecifierSet, VersionSpecifier
from evok.requirements import Requirement

__version__ = "0.19.0"

_APPLICATION_EXPORTS = {
    "Environment": "evok.environment",
    "Project": "evok.project",
    "InMemoryProvider": "evok.resolver",
    "ResolutionGraph": "evok.resolver",
    "Resolver": "evok.resolver",
}


def __getattr__(name: str):
    module = _APPLICATION_EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(globals().keys() | _APPLICATION_EXPORTS.keys())


__all__ = [
    "BitPackedVersion",
    "Environment",
    "InMemoryProvider",
    "Project",
    "Requirement",
    "ResolutionGraph",
    "Resolver",
    "SpecifierSet",
    "VersionSpecifier",
    "__version__",
]
