"""Single-platform resolution targets and lock replay checks."""

from __future__ import annotations

import platform
import re
from dataclasses import dataclass, field

from evok.markers import marker_applies, marker_environment
from evok.pep440 import SpecifierSet
from evok.wheel_tags import HostTags

_PLATFORMS = {
    "macos": ("darwin", "Darwin", "posix"),
    "linux": ("linux", "Linux", "posix"),
    "windows": ("win32", "Windows", "nt"),
}


@dataclass(frozen=True)
class ResolutionTarget:
    """Python and platform compatibility inputs used during resolution."""

    python: str
    implementation: str
    platform: str
    architecture: str
    platform_version: str | None = None
    free_threaded: bool = False
    debug: bool = False
    platform_release: str | None = None
    platform_build: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.python, str) or not re.fullmatch(
            r"3\.\d+(?:\.\d+(?:(?:a|b|rc)\d+)?)?", self.python
        ):
            raise ValueError("Target Python must be a Python 3 version")
        if not isinstance(self.platform, str) or self.platform not in _PLATFORMS:
            raise ValueError("Target platform must be macos, linux, or windows")
        if not isinstance(self.architecture, str) or not re.fullmatch(
            r"[a-zA-Z0-9_]+", self.architecture
        ):
            raise ValueError("Invalid target architecture")
        if not isinstance(self.implementation, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]*", self.implementation
        ):
            raise ValueError("Invalid target implementation")
        if self.platform_version is not None and (
            not isinstance(self.platform_version, str)
            or not re.fullmatch(r"\d+\.\d+", self.platform_version)
        ):
            raise ValueError("Target platform version must have major and minor components")
        if type(self.free_threaded) is not bool or type(self.debug) is not bool:
            raise ValueError("Target ABI flags must be boolean")
        if any(
            value is not None and not isinstance(value, str)
            for value in (self.platform_release, self.platform_build)
        ):
            raise ValueError("Target platform marker values must be strings")

    @classmethod
    def current(cls) -> ResolutionTarget:
        """Capture the current interpreter as a resolution target."""
        tags = HostTags.current()
        version = ".".join(map(str, tags.platform_version)) if tags.platform_version else None
        system = next(
            (name for name, values in _PLATFORMS.items() if values[0] == tags.system), None
        )
        if system is None:
            raise ValueError(f"Unsupported resolution platform: {tags.system}")
        return cls(
            platform.python_version(),
            tags.implementation,
            system,
            {"amd64": "AMD64", "arm64": "ARM64", "win32": "x86"}.get(tags.machine, platform.machine())
            if system == "windows" else platform.machine(),
            version,
            tags.free_threaded,
            tags.debug,
            platform.release(),
            platform.version(),
        )

    @property
    def python_full_version(self) -> str:
        return self.python + ".0" if self.python.count(".") == 1 else self.python

    @property
    def tags(self) -> HostTags:
        floor = None
        if self.platform_version is not None:
            major, minor = self.platform_version.split(".")
            floor = (int(major), int(minor))
        machine = self.architecture.lower()
        if self.platform == "linux" and machine == "arm64":
            machine = "aarch64"
        if self.platform == "macos" and machine == "aarch64":
            machine = "arm64"
        return HostTags(
            int(self.python.split(".")[1]),
            self.implementation,
            _PLATFORMS[self.platform][0],
            machine,
            floor,
            self.free_threaded,
            self.debug,
        )

    def markers(self) -> dict[str, str]:
        tags = self.tags
        system, platform_system, os_name = _PLATFORMS[self.platform]
        environment = {
            "implementation_name": self.implementation,
            "os_name": os_name,
            "platform_machine": self.architecture if self.platform == "windows" else tags.machine,
            "platform_system": platform_system,
            "platform_python_implementation": {"cpython": "CPython", "pypy": "PyPy"}.get(
                self.implementation, self.implementation
            ),
            "python_full_version": self.python_full_version,
            "python_version": f"3.{tags.minor}",
            "sys_platform": system,
            "extra": "",
        }
        if self.implementation == "cpython":
            environment["implementation_version"] = self.python_full_version
        if self.platform_release is not None:
            environment["platform_release"] = self.platform_release
        if self.platform_build is not None:
            environment["platform_version"] = self.platform_build
        return environment


@dataclass
class TargetContext:
    """Track the marker and Python compatibility decisions used for a lock."""

    target: ResolutionTarget
    marker_checks: dict[tuple[str, str], bool] = field(default_factory=dict)
    python_checks: dict[str, bool] = field(default_factory=dict)

    def applies(self, marker: str, extra: str = "") -> bool:
        key = (marker, extra)
        if key not in self.marker_checks:
            self.marker_checks[key] = marker_applies(
                marker, self.target.markers() | {"extra": extra}
            )
        return self.marker_checks[key]

    def allows_python(self, specifier: str) -> bool:
        if specifier not in self.python_checks:
            self.python_checks[specifier] = SpecifierSet(specifier).contains(
                self.target.python_full_version, prereleases=True
            )
        return self.python_checks[specifier]


class TargetMismatch(ValueError):
    """A valid lock target cannot be replayed on this interpreter."""


@dataclass(frozen=True)
class LockedTarget:
    target: ResolutionTarget
    markers: tuple[tuple[str, str, bool], ...]
    python: tuple[tuple[str, bool], ...]

    @classmethod
    def from_context(cls, context: TargetContext) -> LockedTarget:
        return cls(
            context.target,
            tuple(
                sorted(
                    (marker, extra, value)
                    for (marker, extra), value in context.marker_checks.items()
                )
            ),
            tuple(sorted(context.python_checks.items())),
        )

    def check_host(self) -> None:
        expected = self.target.tags
        actual = HostTags.current()
        if (
            actual.minor,
            actual.implementation,
            actual.system,
            actual.machine,
            actual.free_threaded,
            actual.debug,
        ) != (
            expected.minor,
            expected.implementation,
            expected.system,
            expected.machine,
            expected.free_threaded,
            expected.debug,
        ) or (
            expected.platform_version is not None
            and (
                actual.platform_version is None
                or actual.platform_version < expected.platform_version
            )
        ):
            raise TargetMismatch("evok.lock targets a different interpreter or platform; run ev lock")

        environment = marker_environment()
        if any(
            marker_applies(marker, environment | {"extra": extra}) != value
            for marker, extra, value in self.markers
        ) or any(
            SpecifierSet(specifier).contains(environment["python_full_version"], prereleases=True)
            != value
            for specifier, value in self.python
        ):
            raise TargetMismatch("Dependency marker or Requires-Python outcome changed; run ev lock")
