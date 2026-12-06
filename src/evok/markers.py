"""Evaluate dependency markers for the current interpreter and base install."""

from __future__ import annotations

import operator
import os
import platform
import re
import sys
from collections.abc import Mapping

from evok.pep440 import SpecifierSet

_EXTRA_NAME = re.compile(r"[-_.]+")

_TOKEN = re.compile(
    r"""\s*(?:(?P<string>"[^"\r\n]*"|'[^'\r\n]*')|(?P<word>[a-zA-Z_]+)|(?P<op>===|==|!=|<=|>=|~=|[<>()]))"""
)
_COMPARISONS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}
_VERSION_FIELDS = {"implementation_version", "python_version", "python_full_version"}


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


def marker_applies(marker: str, environment: Mapping[str, str] | None = None) -> bool:
    """Check a dependency marker against the supplied or current interpreter."""
    if environment is None:
        environment = marker_environment()
    tokens = []
    marker = marker.strip()
    position = 0
    while position < len(marker):
        token = _TOKEN.match(marker, position)
        if token is None:
            raise ValueError(f"Invalid dependency marker: {marker!r}")
        tokens.append(token.group(token.lastgroup))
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

    def value(token):
        if token.startswith(("'", '"')):
            return token[1:-1]
        if token not in environment:
            raise ValueError(f"Unavailable dependency marker variable: {token!r}")
        return environment[token]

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
