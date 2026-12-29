"""High-performance PEP 440 version arithmetic using 64-bit integer packing.

Encodes epoch, major, minor, patch, and release lifecycle tags into a single scalar integer
for microsecond comparisons and specifier matching without Python object allocation overhead.
"""

from __future__ import annotations

import re
from typing import Any

# Bit-allocation layout for 64-bit packed integer:
# [63..56]: Epoch (8 bits: 0..255)
# [55..42]: Major (14 bits: 0..16,383)
# [41..28]: Minor (14 bits: 0..16,383)
# [27..14]: Patch (14 bits: 0..16,383)
# [13..11]: Stage (3 bits: 0=dev, 1=alpha, 2=beta, 3=rc, 4=final, 5=post)
# [10..0] : Stage Number (11 bits: 0..2,047)

STAGE_DEV = 0
STAGE_ALPHA = 1
STAGE_BETA = 2
STAGE_RC = 3
STAGE_FINAL = 4
STAGE_POST = 5

_VERSION_PATTERN = re.compile(
    r"""
    ^
    v?
    (?:(?P<epoch>[0-9]+)!)?                           # epoch
    (?P<release>[0-9]+(?:\.[0-9]+)*)                  # release segment
    (?P<pre>[-._]?(?P<pre_kind>a|b|rc|alpha|beta|c|pre|preview)[-._]?(?P<pre_num>[0-9]+)?)?  # pre-release
    (?P<post>-(?P<post_implicit>[0-9]+)|[-._]?(?P<post_kind>post|rev|r)[-._]?(?P<post_num>[0-9]+)?)? # post-release
    (?P<dev>[-._]?(?P<dev_kind>dev)[-._]?(?P<dev_num>[0-9]+)?)?                              # dev-release
    (?:\+(?P<local>[a-z0-9]+(?:[-._][a-z0-9]+)*))?   # local version
    $
    """,
    re.VERBOSE | re.IGNORECASE | re.ASCII,
)


def _normalize_stage(
    pre_kind: str | None,
    pre_num: str | None,
    post_kind: str | None,
    post_num: str | None,
    dev_kind: str | None,
    dev_num: str | None,
) -> tuple[int, int]:
    """Map release suffixes to (stage, stage_num) preserving PEP 440 order."""
    if dev_kind is not None:
        num = int(dev_num) if dev_num else 0
        return (STAGE_DEV, num)

    if pre_kind is not None:
        kind = pre_kind.lower()
        num = int(pre_num) if pre_num else 0
        if kind in ("a", "alpha"):
            return (STAGE_ALPHA, num)
        elif kind in ("b", "beta"):
            return (STAGE_BETA, num)
        elif kind in ("rc", "c", "pre", "preview"):
            return (STAGE_RC, num)

    if post_kind is not None:
        num = int(post_num) if post_num else 0
        return (STAGE_POST, num)

    return (STAGE_FINAL, 0)


class BitPackedVersion:
    """PEP 440 Version packed into a 64-bit integer for fast sorting and comparison."""

    __slots__ = (
        "_dev",
        "_packed",
        "_post",
        "_pre",
        "_raw",
        "epoch",
        "local",
        "release",
        "stage",
        "stage_num",
    )

    def __init__(self, raw_version: str) -> None:
        self._raw = raw_version.strip()
        match = _VERSION_PATTERN.match(self._raw)
        if not match:
            raise ValueError(f"Invalid PEP 440 version string: {raw_version!r}")

        groups = match.groupdict()
        self.epoch = int(groups["epoch"]) if groups["epoch"] else 0
        self.release = tuple(int(seg) for seg in groups["release"].split("."))
        self.local = re.sub(r"[-_.]", ".", groups["local"].lower()) if groups["local"] else None
        if self.local:
            self.local = ".".join(
                str(int(part)) if part.isdigit() else part for part in self.local.split(".")
            )

        pre_kind = groups["pre_kind"]
        post_kind = groups["post_kind"] or ("post" if groups["post_implicit"] else None)
        post_num = groups["post_num"] or groups["post_implicit"]
        self._pre = (
            _normalize_stage(pre_kind, groups["pre_num"], None, None, None, None)
            if pre_kind
            else None
        )
        self._post = int(post_num or 0) if post_kind else None
        self._dev = int(groups["dev_num"] or 0) if groups["dev_kind"] else None

        self.stage, self.stage_num = _normalize_stage(
            groups["pre_kind"],
            groups["pre_num"],
            post_kind,
            post_num,
            groups["dev_kind"],
            groups["dev_num"],
        )

        major = self.release[0] if len(self.release) > 0 else 0
        minor = self.release[1] if len(self.release) > 1 else 0
        patch = self.release[2] if len(self.release) > 2 else 0

        # Pack into 64-bit integer if within limits, otherwise fallback
        if (
            self.epoch < 256
            and major < 16384
            and minor < 16384
            and patch < 16384
            and len(self.release) <= 3
            and self.stage_num < 2048
            and sum(part is not None for part in (self._pre, self._post, self._dev)) <= 1
        ):
            self._packed = (
                (self.epoch << 56)
                | (major << 42)
                | (minor << 28)
                | (patch << 14)
                | (self.stage << 11)
                | self.stage_num
            )
        else:
            self._packed = None

    @property
    def is_prerelease(self) -> bool:
        return self._pre is not None or self._dev is not None

    @property
    def is_postrelease(self) -> bool:
        return self._post is not None

    @property
    def is_devrelease(self) -> bool:
        return self._dev is not None

    @property
    def packed(self) -> int | None:
        return self._packed

    @property
    def normalized(self) -> str:
        """Return the PEP 440 spelling while preserving the release components."""
        version = f"{self.epoch}!" if self.epoch else ""
        version += ".".join(map(str, self.release))
        if self._pre is not None:
            stage, number = self._pre
            tag = {STAGE_ALPHA: "a", STAGE_BETA: "b", STAGE_RC: "rc"}[stage]
            version += f"{tag}{number}"
        if self._post is not None:
            version += f".post{self._post}"
        if self._dev is not None:
            version += f".dev{self._dev}"
        if self.local is not None:
            version += f"+{self.local}"
        return version

    def _release_key(self) -> tuple[int, tuple[int, ...]]:
        end = len(self.release)
        while end > 1 and self.release[end - 1] == 0:
            end -= 1
        return self.epoch, self.release[:end]

    def _public_key(self) -> tuple[Any, ...]:
        pre = self._pre or (STAGE_FINAL, 0)
        if self._pre is None and self._post is None and self._dev is not None:
            pre = (STAGE_DEV, 0)
        post = -1 if self._post is None else self._post
        dev = float("inf") if self._dev is None else self._dev
        return (*self._release_key(), pre, post, dev)

    def _local_key(self) -> tuple:
        return (
            tuple((1, int(part)) if part.isdigit() else (0, part) for part in self.local.split("."))
            if self.local
            else ()
        )

    def _full_key(self) -> tuple[Any, ...]:
        return (*self._public_key(), self._local_key())

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, BitPackedVersion):
            if isinstance(other, str):
                try:
                    other = BitPackedVersion(other)
                except ValueError:
                    return False
            else:
                return False
        if self._packed is not None and other._packed is not None:
            return self._packed == other._packed and self.local == other.local
        return self._full_key() == other._full_key()

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, BitPackedVersion):
            if isinstance(other, str):
                other = BitPackedVersion(other)
            else:
                return NotImplemented
        if self._packed is not None and other._packed is not None:
            if self._packed != other._packed:
                return self._packed < other._packed
            return self._local_key() < other._local_key()
        return self._full_key() < other._full_key()

    def __le__(self, other: object) -> bool:
        return self == other or self < other

    def __gt__(self, other: object) -> bool:
        return not (self <= other)

    def __ge__(self, other: object) -> bool:
        return not (self < other)

    def __hash__(self) -> int:
        return hash(self._full_key())

    def __repr__(self) -> str:
        return f"BitPackedVersion('{self._raw}', packed={hex(self._packed) if self._packed else 'fallback'})"

    def __str__(self) -> str:
        return self._raw


class VersionSpecifier:
    """Single PEP 440 version specifier clause (e.g. '>=1.2.0', '<2.0', '==1.2.*', '~=1.4.2')."""

    def __init__(self, clause: str) -> None:
        clause = clause.strip()
        match = re.fullmatch(r"(===|~=|==|!=|<=|>=|<|>)[ \t]*(.*)", clause)
        if match is None:
            raise ValueError(f"Invalid version specifier: {clause!r}")
        self.op, self.target_str = match.groups()
        if self.op == "===":
            if re.search(r"[\s;)]", self.target_str):
                raise ValueError(f"Invalid arbitrary version specifier: {clause!r}")
            return
        self.is_wildcard = self.target_str.endswith(".*")
        if self.is_wildcard:
            prefix = self.target_str[:-2]
            if self.op not in {"==", "!="} or not re.fullmatch(
                r"[vV]?(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*", prefix
            ):
                raise ValueError(f"Invalid wildcard specifier: {clause!r}")
            version = BitPackedVersion(prefix)
            self.prefix_epoch = version.epoch
            self.prefix_parts = version.release
        else:
            self.target = BitPackedVersion(self.target_str)
            if self.target.local and self.op not in {"==", "!="}:
                raise ValueError(f"Local version requires an equality specifier: {clause!r}")
            if self.op == "~=" and len(self.target.release) < 2:
                raise ValueError(f"Compatible release specifier needs two components: {clause!r}")

    def contains(self, v: BitPackedVersion | str) -> bool:
        if self.op == "===":
            return str(v).lower() == self.target_str.lower()
        ver = v if isinstance(v, BitPackedVersion) else BitPackedVersion(v)

        if self.is_wildcard:
            return self._has_prefix(ver, self.prefix_epoch, self.prefix_parts) == (self.op == "==")

        # An exact specifier without a local label matches all local builds of its version.
        equal = (
            ver == self.target
            if self.target.local
            else ver._public_key() == self.target._public_key()
        )
        if self.op == "==":
            return equal
        elif self.op == "!=":
            return not equal
        lhs, rhs = ver._public_key(), self.target._public_key()
        if self.op == "<":
            if not self.target.is_prerelease:
                # A final release or post release excludes its own prerelease family.
                epoch, release, pre, post, _ = rhs
                stage = pre if self.target.is_postrelease else (STAGE_DEV, 0)
                rhs = (epoch, release, stage, post, 0)
            return lhs < rhs
        elif self.op == "<=":
            return lhs <= rhs
        elif self.op == ">":
            return lhs > rhs and not (
                ver.is_postrelease
                and not self.target.is_postrelease
                and not self.target.is_devrelease
                and ver._release_key() == self.target._release_key()
                and ver._pre == self.target._pre
            )
        elif self.op == ">=":
            return lhs >= rhs
        elif self.op == "~=":
            # PEP 440 compatible release: ~=X.Y.Z is >= X.Y.Z, == X.Y.*
            return lhs >= rhs and self._has_prefix(ver, self.target.epoch, self.target.release[:-1])
        return False

    @staticmethod
    def _has_prefix(version: BitPackedVersion, epoch: int, prefix: tuple[int, ...]) -> bool:
        release = version.release + (0,) * max(0, len(prefix) - len(version.release))
        return version.epoch == epoch and release[: len(prefix)] == prefix

    def __contains__(self, v: BitPackedVersion | str) -> bool:
        return self.contains(v)

    def __repr__(self) -> str:
        return f"VersionSpecifier('{self.op}{self.target_str}')"


class SpecifierSet:
    """Set of PEP 440 version constraints, comma-separated."""

    def __init__(self, specifiers: str = "") -> None:
        self.raw = specifiers.strip()
        self.clauses: list[VersionSpecifier] = []
        if self.raw:
            for part in self.raw.split(","):
                part = part.strip()
                if part:
                    self.clauses.append(VersionSpecifier(part))

    def contains(self, v: BitPackedVersion | str, prereleases: bool = False) -> bool:
        try:
            ver = v if isinstance(v, BitPackedVersion) else BitPackedVersion(v)
        except ValueError:
            return bool(self.clauses) and all(c.op == "===" and c.contains(v) for c in self.clauses)
        if not prereleases and ver.is_prerelease:
            # Only match prerelease if explicitly requested in a clause
            has_prerelease_spec = any(
                c.target.is_prerelease for c in self.clauses if hasattr(c, "target")
            )
            if not has_prerelease_spec:
                return False
        return all(c.contains(ver) for c in self.clauses)

    def filter(
        self, versions: list[BitPackedVersion | str], prereleases: bool = False
    ) -> list[BitPackedVersion]:
        parsed = [v if isinstance(v, BitPackedVersion) else BitPackedVersion(v) for v in versions]
        return [v for v in parsed if self.contains(v, prereleases=prereleases)]

    def __contains__(self, v: BitPackedVersion | str) -> bool:
        return self.contains(v)

    def __repr__(self) -> str:
        return f"SpecifierSet('{self.raw}')"
