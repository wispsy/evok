"""Serialize static project metadata shared by wheel and source builds."""

from __future__ import annotations

import re
from collections.abc import Mapping
from email.headerregistry import Address
from pathlib import Path

from evok_build.project import Project

_VERSION = re.compile(
    r"""
    \s*v?
    (?:(?P<epoch>[0-9]+)!)?
    (?P<release>[0-9]+(?:\.[0-9]+)*)
    (?:[-_.]?(?P<pre>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<pre_number>[0-9]+)?)?
    (?:-(?P<legacy_post>[0-9]+)
       |[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_number>[0-9]+)?)?
    (?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_number>[0-9]+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
    \s*
    """,
    re.ASCII | re.IGNORECASE | re.VERBOSE,
)
_PRE = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}
_DIRECT_REFERENCE = re.compile(r"^\s*[\w.-]+(?:\s*\[[^\]]*\])?\s*@", re.ASCII)
_README_TYPES = {".md": "text/markdown", ".rst": "text/x-rst"}


def normalize_version(version: str) -> str:
    """Normalize a PEP 440 version for archive and metadata names."""
    match = _VERSION.fullmatch(version)
    if not match:
        raise ValueError(f"Invalid PEP 440 project.version: {version!r}")
    parsed = match.groupdict()
    result = ".".join(str(int(part)) for part in parsed["release"].split("."))
    if epoch := int(parsed["epoch"] or 0):
        result = f"{epoch}!{result}"
    if pre := parsed["pre"]:
        pre = pre.lower()
        result += f"{_PRE.get(pre, pre)}{int(parsed['pre_number'] or 0)}"
    if parsed["legacy_post"] is not None or parsed["post"]:
        result += f".post{int(parsed['legacy_post'] or parsed['post_number'] or 0)}"
    if parsed["dev"]:
        result += f".dev{int(parsed['dev_number'] or 0)}"
    if local := parsed["local"]:
        result += "+" + ".".join(
            str(int(part)) if part.isdigit() else part.lower() for part in re.split(r"[-_.]", local)
        )
    return result


def _contacts(people, field: str):
    names = []
    addresses = []
    for person in people:
        name, email = person.get("name"), person.get("email")
        if email:
            addresses.append(str(Address(display_name=name or "", addr_spec=email)))
        elif name:
            names.append(name)
    if names:
        yield field, ", ".join(names)
    if addresses:
        yield f"{field}-email", ", ".join(addresses)


def _optional_requirement(requirement: str, extra: str) -> str:
    if _DIRECT_REFERENCE.match(requirement):
        # A URI can itself contain semicolons. Its marker follows whitespace.
        parts = re.split(r"\s+;", requirement, maxsplit=1)
        separator = " ; "
    else:
        parts = requirement.split(";", maxsplit=1)
        separator = "; "
    constraint = f"({parts[1].strip()}) and " if len(parts) == 2 else ""
    return f"{parts[0].strip()}{separator}{constraint}extra == '{extra}'"


def build_metadata(project: Project, version: str, license_paths: tuple[Path, ...]) -> bytes:
    meta = project.metadata
    declared = project.config["project"]
    import_metadata = "import-names" in declared or "import-namespaces" in declared
    fields = [
        ("Metadata-Version", "2.5" if import_metadata else "2.4"),
        ("Name", meta.name),
        ("Version", version),
        ("Summary", meta.description),
        ("Requires-Python", meta.requires_python),
    ]
    for key, field in (("authors", "Author"), ("maintainers", "Maintainer")):
        fields.extend(_contacts(declared.get(key, ()), field))
    if keywords := declared.get("keywords"):
        fields.append(("Keywords", ",".join(keywords)))
    for value in declared.get("classifiers", ()):
        fields.append(("Classifier", value))
    for label, url in declared.get("urls", {}).items():
        fields.append(("Project-URL", f"{label}, {url}"))
    if import_metadata:
        import_names = declared.get("import-names", ())
        namespaces = declared.get("import-namespaces", ())
        short_names = {name.partition(";")[0].strip() for name in import_names}
        short_namespaces = {name.partition(";")[0].strip() for name in namespaces}
        if short_names & short_namespaces:
            raise ValueError("An import name cannot also be an import namespace")
        if "import-names" in declared:
            fields.extend(("Import-Name", name) for name in import_names or ("",))
        fields.extend(("Import-Namespace", name) for name in namespaces)

    license_value = declared.get("license")
    if isinstance(license_value, str):
        fields.append(("License-Expression", license_value))
    elif isinstance(license_value, Mapping):
        if "file" in license_value:
            value = (project.root / license_value["file"]).read_text(encoding="utf-8")
        else:
            value = license_value["text"]
        fields.append(("License", "\n        ".join(value.strip().splitlines())))
    fields.extend(("License-File", path.as_posix()) for path in license_paths)

    fields.extend(("Requires-Dist", dependency) for dependency in meta.dependencies)
    seen = set()
    for name, requirements in meta.optional_dependencies.items():
        extra = re.sub(r"[-_.]+", "-", name).lower()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", extra) or extra in seen:
            raise ValueError(f"Invalid or duplicate normalized extra {name!r}")
        seen.add(extra)
        fields.append(("Provides-Extra", extra))
        fields.extend(("Requires-Dist", _optional_requirement(dep, extra)) for dep in requirements)

    readme = declared.get("readme")
    description = ""
    if isinstance(readme, str):
        description = (project.root / readme).read_text(encoding="utf-8")
        fields.append(
            (
                "Description-Content-Type",
                _README_TYPES.get(Path(readme).suffix.lower(), "text/plain"),
            )
        )
    elif isinstance(readme, Mapping):
        if "file" in readme:
            description = (project.root / readme["file"]).read_text(encoding="utf-8")
        else:
            description = readme["text"]
        fields.append(("Description-Content-Type", readme["content-type"]))
    lines = []
    for field, value in fields:
        if value is not None:
            if field != "License" and ("\n" in value or "\r" in value):
                raise ValueError(f"{field} cannot contain a newline")
            lines.append(f"{field}: {value}")
    return ("\n".join(lines) + "\n\n" + description).encode()
