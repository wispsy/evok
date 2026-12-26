"""Plan localized edits to a project's static dependency declarations."""

from __future__ import annotations

import difflib
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from evok.markers import marker_applies
from evok.project_files import project_mutex, replace_project_file
from evok.resolver import Requirement, canonical_name, dependency_name

_PROJECT_KEY = r"""(?:project|"project"|'project')"""
_DEPS_KEY = r"""(?:dependencies|"dependencies"|'dependencies')"""
_ARRAY = re.compile(
    rf"^[ \t]*(?:{_PROJECT_KEY}[ \t]*\.[ \t]*)?{_DEPS_KEY}[ \t]*=[ \t]*(\[)", re.MULTILINE
)
_TABLE = re.compile(
    rf"^[ \t]*\[[ \t]*{_PROJECT_KEY}[ \t]*\][ \t]*(?:#[^\r\n]*)?(?:\r?\n|$)", re.MULTILINE
)
_ARRAY_TOKEN = re.compile(
    r"""(?P<trivia>[ \t\r\n]+|\#[^\r\n]*)|(?P<string>"(?:\\[^\r\n]|[^"\\\r\n])*"|'[^'\r\n]*')"""
    r"""|(?P<comma>,)|(?P<close>\])"""
)
_PROBE = "evok-edit-probe"


@dataclass(frozen=True)
class DependencyEdit:
    path: Path
    before: str
    after: str
    encoding: str = "utf-8"

    def preview(self) -> str:
        return "".join(
            difflib.unified_diff(
                self.before.splitlines(keepends=True),
                self.after.splitlines(keepends=True),
                fromfile=self.path.name,
                tofile=self.path.name,
            )
        )

    def execute(self) -> bool:
        with project_mutex(self.path.parent):
            if self.path.read_bytes() != self.before.encode(self.encoding):
                raise ValueError(f"{self.path.name} changed after this edit was planned")
            if self.before == self.after:
                return False
            replace_project_file(self.path, self.after.encode(self.encoding))
        return True


def _dependency_array(text, previous, updated):
    """Find the array by verifying that a temporary edit changes exactly one TOML value."""
    expected = updated([_PROBE])
    for match in _ARRAY.finditer(text):
        opening = match.start(1)
        cursor = opening + 1
        tokens = []
        while token := _ARRAY_TOKEN.match(text, cursor):
            cursor = token.end()
            if token.lastgroup == "close":
                probe = text[:opening] + f'["{_PROBE}"]' + text[cursor:]
                if _matches(probe, expected):
                    values = [
                        tomllib.loads("item = " + t[0])["item"]
                        for t in tokens
                        if t.lastgroup == "string"
                    ]
                    if values == previous:
                        return opening, token.start(), tokens
                break
            if token.lastgroup != "trivia":
                tokens.append(token)
    raise ValueError("Expected dependencies as an array of single-line TOML strings")


def _matches(text, expected):
    try:
        return tomllib.loads(text) == expected
    except tomllib.TOMLDecodeError:
        return False


def _insert_field(text, document, additions, newline):
    project = document["project"]
    expected = document | {"project": project | {"dependencies": additions}}
    for match in _TABLE.finditer(text):
        position = match.end()
        separator = "" if text[position - 1] == "\n" else newline
        entry = separator + f"dependencies = {json.dumps(additions, ensure_ascii=False)}" + newline
        result = text[:position] + entry + text[position:]
        if _matches(result, expected):
            return result
    raise ValueError("Add a [project] table with a dependencies array before editing dependencies")


def _append(text, opening, closing, tokens, additions, newline):
    encoded = [json.dumps(value, ensure_ascii=False) for value in additions]
    values = [token for token in tokens if token.lastgroup == "string"]
    closing_line = text.rfind("\n", opening, closing) + 1
    if closing_line > opening and not text[closing_line:closing].strip():
        indent = text[closing_line:closing] + "    "
        if values:
            value_line = text.rfind("\n", opening, values[-1].start()) + 1
            if value_line > opening and not text[value_line : values[-1].start()].strip():
                indent = text[value_line : values[-1].start()]
        lines = "".join(indent + value + "," + newline for value in encoded)
        text = text[:closing_line] + lines + text[closing_line:]
        if tokens and tokens[-1].lastgroup == "string":
            position = tokens[-1].end()
            text = text[:position] + "," + text[position:]
        return text
    position = values[-1].end() if values else opening + 1
    insertion = (", " if values else "") + ", ".join(encoded)
    return text[:position] + insertion + text[position:]


def _remove(text, tokens, removed):
    edits = []
    index = 0
    remove_comma = False
    for token in tokens:
        if token.lastgroup == "string":
            remove_comma = removed[index]
            index += 1
        if remove_comma:
            edits.append(token.span())
    for start, end in reversed(edits):
        text = text[:start] + text[end:]
    return text


def plan_dependency_edit(
    project: Path | str, *, add: tuple[str, ...] = (), remove: tuple[str, ...] = ()
) -> DependencyEdit:
    """Plan a single add or remove operation without rewriting unrelated TOML."""
    path = Path(project).resolve() / "pyproject.toml"
    before = path.read_bytes().decode()
    after = edit_dependency_array(before, add=add, remove=remove)
    return DependencyEdit(path, before, after)


def edit_dependency_array(
    before: str, *, add: tuple[str, ...], remove: tuple[str, ...], inline: bool = False
) -> str:
    """Edit the dependency array in a project document or a PEP 723 TOML body."""
    if add and remove:
        raise ValueError("Plan addition and removal as separate edits")
    document = tomllib.loads(before)
    declared = document if inline else document.get("project")
    if not isinstance(declared, dict) or (
        not inline and "dependencies" in declared.get("dynamic", [])
    ):
        raise ValueError("Dependency edits require static project metadata")
    previous = declared.get("dependencies", [])
    if not isinstance(previous, list) or any(not isinstance(dep, str) for dep in previous):
        raise ValueError("Dependencies must be an array of strings")

    def updated(values):
        result = declared | {"dependencies": values}
        return result if inline else document | {"project": result}

    newline = "\r\n" if "\r\n" in before else "\n"
    if add:
        by_name = {dependency_name(dep) for dep in previous}
        additions = []
        for value in add:
            value = value.strip()
            requirement = Requirement.parse(value)
            if requirement.marker is not None:
                marker_applies(requirement.marker)
            if value in previous or value in additions:
                continue
            if requirement.name in by_name:
                raise ValueError(
                    f"{requirement.name} is already declared; remove it before adding a different requirement"
                )
            by_name.add(requirement.name)
            additions.append(value)
        if not additions:
            after = before
        elif inline and "dependencies" not in declared:
            after = f"dependencies = {json.dumps(additions, ensure_ascii=False)}{newline}" + before
        elif "dependencies" not in declared:
            after = _insert_field(before, document, additions, newline)
        else:
            after = _append(before, *_dependency_array(before, previous, updated), additions, newline)
        expected = previous + additions
    else:
        if any(not re.fullmatch(r"[a-zA-Z0-9]+(?:[-_.]+[a-zA-Z0-9]+)*", name) for name in remove):
            raise ValueError("Remove expects package names")
        names = {canonical_name(value) for value in remove}
        removed = [dependency_name(dep) in names for dep in previous]
        if any(removed):
            _, _, tokens = _dependency_array(before, previous, updated)
            after = _remove(before, tokens, removed)
        else:
            after = before
        expected = [value for value, drop in zip(previous, removed, strict=True) if not drop]
    if after != before and not _matches(after, updated(expected)):
        raise ValueError("Dependency edit would change unrelated metadata")
    return after
