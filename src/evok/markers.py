"""Evaluate dependency markers for the current interpreter and base install."""

from __future__ import annotations

import operator
import os
import platform
import re
import sys
from collections.abc import Callable, Mapping

from evok.pep440 import SpecifierSet

_EXTRA_NAME = re.compile(r"[-_.]+")

_TOKEN = re.compile(r"""[ \t]*("[^"\r\n]*"|'[^'\r\n]*'|[a-zA-Z_][a-zA-Z_.]*|===|==|!=|<=|>=|~=|[<>()])""")
_COMPARISONS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}
_VERSION_FIELDS = {"implementation_version", "python_version", "python_full_version"}
_VARIABLES = _VERSION_FIELDS | {
    "implementation_name", "os_name", "platform_machine", "platform_release",
    "platform_system", "platform_version", "platform_python_implementation", "sys_platform",
    "extra", "extras", "dependency_groups",
}
_ALIASES = {
    "os.name": "os_name",
    "sys.platform": "sys_platform",
    "platform.machine": "platform_machine",
    "platform.version": "platform_version",
    "platform.python_implementation": "platform_python_implementation",
    "python_implementation": "platform_python_implementation",
}


def marker_environment() -> dict[str, str]:
    """Capture the current interpreter's base dependency marker values."""
    return {
        "implementation_name": sys.implementation.name,
        "implementation_version": platform.python_version(),
        "os_name": os.name,
        "platform_machine": platform.machine(),
        "platform_release": platform.release(),
        "platform_system": platform.system(),
        "platform_version": platform.version(),
        "platform_python_implementation": platform.python_implementation(),
        "python_full_version": platform.python_version(),
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        "sys_platform": sys.platform,
        "extra": "",
    }


def _parse_marker(marker: str, compare: Callable[[str, str, str], bool]) -> bool:
    tokens = []
    marker = marker.strip(" \t")
    position = 0
    while position < len(marker):
        token = _TOKEN.match(marker, position)
        if token is None:
            raise ValueError(f"Invalid dependency marker: {marker!r}")
        tokens.append(token[1])
        position = token.end()
    remaining = iter(tokens)
    current = next(remaining, None)

    def consume():
        nonlocal current
        if current is None:
            raise ValueError(f"Incomplete dependency marker: {marker!r}")
        token = current
        current = next(remaining, None)
        return token

    def atom():
        left = consume()
        if left == "(":
            result = expression()
            if consume() != ")":
                raise ValueError(f"Unclosed group in dependency marker: {marker!r}")
            return result
        op = consume()
        if op == "not" and current == "in":
            op += " " + consume()
        right = consume()
        if op not in _COMPARISONS and op not in {"~=", "===", "in", "not in"}:
            raise ValueError(f"Invalid comparison in dependency marker: {marker!r}")
        operands = tuple(_ALIASES.get(token, token) for token in (left, right))
        for token in operands:
            if not token.startswith(("'", '"')) and token not in _VARIABLES:
                raise ValueError(f"Unknown dependency marker variable: {token!r}")
        return compare(operands[0], op, operands[1])

    def conjunction():
        result = atom()
        while current == "and":
            consume()
            result = atom() and result
        return result

    def expression():
        result = conjunction()
        while current == "or":
            consume()
            result = conjunction() or result
        return result

    matches = expression()
    if current is not None:
        raise ValueError(f"Unexpected token in dependency marker: {marker!r}")
    return matches


def validate_marker(marker: str) -> None:
    """Validate PEP 508 marker syntax without evaluating interpreter values."""
    _parse_marker(marker, lambda left, op, right: False)


def marker_applies(marker: str, environment: Mapping[str, str] | None = None) -> bool:
    """Check a dependency marker against the supplied or current interpreter."""
    values = marker_environment() if environment is None else environment

    def value(token):
        if token.startswith(("'", '"')):
            return token[1:-1]
        if token not in values:
            raise ValueError(f"Unavailable dependency marker variable: {token!r}")
        return values[token]

    def compare(left, op, right):
        lhs, rhs = value(left), value(right)
        if "extra" in (left, right):
            lhs, rhs = (_EXTRA_NAME.sub("-", field).lower() for field in (lhs, rhs))
        if op == "in":
            return lhs in rhs
        if op == "not in":
            return lhs not in rhs
        if op == "===":
            return lhs.lower() == rhs.lower()
        if (left in _VERSION_FIELDS or right in _VERSION_FIELDS) and (
            op in _COMPARISONS or op == "~="
        ):
            return SpecifierSet(op + rhs).contains(lhs, prereleases=True)
        if op in {"==", "!="} or (op in _COMPARISONS and "platform_release" in (left, right)):
            return _COMPARISONS[op](lhs, rhs)
        raise ValueError(f"Unsupported comparison in dependency marker: {marker!r}")

    return _parse_marker(marker, compare)
