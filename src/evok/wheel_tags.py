"""Wheel filenames and supported host compatibility tags."""

from __future__ import annotations

import itertools
import os
import platform
import re
import struct
import sys
import sysconfig
from dataclasses import dataclass

_WHEEL_FILENAME = re.compile(
    r"(?P<distribution>[A-Za-z0-9_.]+)-(?P<version>[A-Za-z0-9_.!+]+)"
    r"(?:-(?P<build>[0-9][A-Za-z0-9_.]*))?"
    r"-(?P<python>[a-z0-9_.]+)-(?P<abi>[a-z0-9_.]+)-(?P<platform>[a-z0-9_.]+)\.whl"
)
_TAG_PART = re.compile(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*")
_MAC_TAG = re.compile(r"macosx_(\d+)_(\d+)_(arm64|x86_64|universal2)")
_MANYLINUX = re.compile(r"manylinux_(\d+)_(\d+)_(aarch64|x86_64)")
_LEGACY_LINUX = {"manylinux1": (2, 5), "manylinux2010": (2, 12), "manylinux2014": (2, 17)}

Tag = tuple[str, str, str]
Preference = tuple[int, int, int, int, int, int]


@dataclass(frozen=True)
class WheelName:
    distribution: str
    version: str
    build: tuple[int, str]
    tags: tuple[Tag, ...]

    @classmethod
    def parse(cls, filename: str) -> WheelName | None:
        if len(filename) > 255:
            return None
        match = _WHEEL_FILENAME.fullmatch(filename)
        if match is None:
            return None
        groups = (match["python"], match["abi"], match["platform"])
        if any(not _TAG_PART.fullmatch(group) for group in groups):
            return None
        build = re.fullmatch(r"(\d+)(.*)", match["build"] or "0")
        tags = tuple(itertools.product(*(group.split(".") for group in groups)))
        return cls(match["distribution"], match["version"], (int(build[1]), build[2]), tags)


@dataclass(frozen=True)
class HostTags:
    """The CPython ABI and deployment floors of the active interpreter."""

    minor: int
    implementation: str
    system: str
    machine: str
    platform_version: tuple[int, int] | None
    free_threaded: bool = False
    debug: bool = False

    @classmethod
    def current(cls) -> HostTags:
        machine = platform.machine().lower() if struct.calcsize("P") == 8 else ""
        version = None
        if sys.platform == "win32":
            machine = sysconfig.get_platform().removeprefix("win-")
        elif sys.platform == "darwin":
            release = platform.mac_ver()[0]
            if match := re.match(r"(\d+)\.(\d+)", release):
                version = (int(match[1]), int(match[2]))
        elif sys.platform == "linux":
            try:
                release = os.confstr("CS_GNU_LIBC_VERSION") or ""
            except (OSError, ValueError):
                release = ""
            if match := re.fullmatch(r"glibc (\d+)\.(\d+)", release):
                version = (int(match[1]), int(match[2]))
        return cls(
            sys.version_info.minor,
            sys.implementation.name,
            sys.platform,
            machine,
            version,
            bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
            bool(sysconfig.get_config_var("Py_DEBUG")),
        )

    def preference(self, tags: tuple[Tag, ...]) -> Preference | None:
        return max(
            (score for tag in tags if (score := self._preference(tag)) is not None), default=None
        )

    def _preference(self, tag: Tag) -> Preference | None:
        python, abi, wheel_platform = tag
        target = self._platform(wheel_platform)
        if target is None:
            return None
        if self.implementation == "cpython":
            current = f"cp3{self.minor}"
            abi_base = current + ("t" if self.free_threaded else "")
            if python == current and wheel_platform != "any":
                if self.debug and abi == abi_base + "d":
                    return (6, self.minor, *target)
                if abi == abi_base:
                    return (5, self.minor, *target)
            if (match := re.fullmatch(r"cp3(\d+)", python)) and wheel_platform != "any":
                minor = int(match[1])
                if abi == "abi3" and not self.free_threaded and 2 <= minor <= self.minor:
                    return (4, minor, *target)
            if python == current and abi == "none":
                return (3 if wheel_platform != "any" else 1, self.minor, *target)
        if abi == "none":
            kind = 2 if wheel_platform != "any" else 1
            if python == "py3":
                return (kind, self.minor, *target)
            if (match := re.fullmatch(r"py3(\d+)", python)) and int(match[1]) <= self.minor:
                return (kind, int(match[1]), *target)
        return None

    def _platform(self, tag: str) -> tuple[int, int, int, int] | None:
        if tag == "any":
            return (0, 0, 0, 0)
        if self.system == "win32":
            architecture = {"x86_64": "amd64", "aarch64": "arm64"}.get(self.machine, self.machine)
            if architecture in {"amd64", "arm64"} and tag == f"win_{architecture}":
                return (1, 0, 0, 0)
            return None
        if self.platform_version is None:
            return None
        if self.system == "darwin" and (match := _MAC_TAG.fullmatch(tag)):
            version = (int(match[1]), int(match[2]))
            arch = match[3]
            if self.machine not in {"arm64", "x86_64"} or arch not in {self.machine, "universal2"}:
                return None
            if version <= self.platform_version and (arch != "arm64" or version >= (11, 0)):
                return (1, *version, int(arch == self.machine))
        if self.system == "linux" and self.machine in {"aarch64", "x86_64"}:
            if tag == f"linux_{self.machine}":
                return (1, 0, 0, 0)
            if (match := _MANYLINUX.fullmatch(tag)) and match[3] == self.machine:
                version = (int(match[1]), int(match[2]))
            else:
                family, _, arch = tag.partition("_")
                if arch != self.machine or family not in _LEGACY_LINUX:
                    return None
                version = _LEGACY_LINUX[family]
            floor = (2, 17) if self.machine == "aarch64" else (2, 5)
            if floor <= version <= self.platform_version:
                return (2, *version, 0)
        return None
