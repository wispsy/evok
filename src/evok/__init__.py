"""Evok: Pure-Python high-performance package manager and virtualization runtime."""

from evok.environment import Environment
from evok.pep440 import BitPackedVersion, SpecifierSet, VersionSpecifier
from evok.project import Project
from evok.resolver import InMemoryProvider, Requirement, ResolutionGraph, Resolver

__version__ = "0.11.0"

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
